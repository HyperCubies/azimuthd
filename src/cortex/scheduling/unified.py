"""One due-time owner; platform/domain ledgers remain the business receipts."""
import asyncio
import json
import logging
import hmac
import inspect
from pathlib import Path
import time

log = logging.getLogger(__name__)

TICK_HEADER = 'X-Cortex-Scheduler'


def scheduler_platforms(spec):
    """The adapters selected by the scheduler configuration."""
    configured = spec.get('platforms', [])
    if not isinstance(configured, list) or any(not isinstance(name, str) or not name for name in configured):
        raise ValueError('unified_scheduler.platforms must be a list of platform names')
    legacy = (platform for key, platform in (('slack', 'slack'), ('fade', 'qq')) if key in spec)
    return tuple(dict.fromkeys((*legacy, *configured)))


def tick_credential(spec):
    token = Path(spec['credential_file']).read_text().strip()
    if not token:
        raise ValueError('empty scheduler credential')
    return token


def authenticated_tick(spec, supplied):
    return bool(supplied) and hmac.compare_digest(tick_credential(spec).encode(), supplied.encode())


def record_tick(store, name, *, at, receipt):
    store.db.execute("INSERT INTO imports VALUES('cortex.scheduler','source-receipt',?,?) "
                     "ON CONFLICT(source,kind,source_id) DO UPDATE SET dest_id=excluded.dest_id",
                     (name, json.dumps({'tick_at':at,'receipt':receipt}, ensure_ascii=False)))


class UnifiedScheduler:
    def __init__(self, store, config, wakeups):
        self.store, self.config, self.wakeups = store, config, wakeups
        self.stop = wakeups.stop
        self.spec = config['unified_scheduler']
        from functools import partial
        from ..platform_registry import activate
        self.minute_sources = {}
        for platform in scheduler_platforms(self.spec):
            adapter = activate(platform)
            if adapter is None:
                raise ValueError(f'unknown scheduler platform: {platform}')
            for name, (key, callback) in adapter.ticks.items():
                if key not in self.spec:
                    continue
                if name in self.minute_sources:
                    raise ValueError(f'duplicate scheduler source: {name}')
                self.minute_sources[name] = partial(callback, self.spec[key])

    async def minute(self, name, *, now=None):
        now=time.time() if now is None else float(now)
        slot=int(now//60)
        old=self.store.db.execute(
            "SELECT dest_id FROM imports WHERE source='cortex.scheduler' AND kind='source-receipt' AND source_id=?",
            (name,)).fetchone()
        if old and int(json.loads(old[0])['tick_at']//60)>=slot:
            return slot
        # Work can include SQLite locks or Slack history projections. Never
        # block the dispatcher or an independent timer source on this work.
        receipt=await asyncio.to_thread(self.minute_sources[name],now)
        if inspect.isawaitable(receipt):
            receipt = await receipt
        record_tick(self.store,name,at=now,receipt=receipt)
        return slot

    async def qq(self, scope):
        import httpx
        socket=self.config[f'qq_{scope}_http_socket']
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket),
                                     base_url='http://qq-scheduler',timeout=None) as client:
            result=await client.post('/internal/scheduler/tick',
                                     headers={TICK_HEADER: tick_credential(self.spec)})
            result.raise_for_status()
            return result.json()

    async def run(self):
        async def run_minute(name):
            while not self.stop.is_set():
                try:
                    slot=await self.minute(name)
                    delay=max(0,(slot+1)*60-time.time())
                except Exception as exc:
                    log.warning('Scheduled source %s tick failed: %s',name,exc)
                    delay=self.wakeups.interval
                try:
                    await asyncio.wait_for(self.stop.wait(),delay)
                except TimeoutError:
                    pass

        async def run_qq(scope):
            next_in=0.
            while not self.stop.is_set():
                if next_in:
                    try:
                        await asyncio.wait_for(self.stop.wait(),next_in)
                        return
                    except TimeoutError:
                        pass
                try:
                    result=await self.qq(scope)
                    if result['runs']:
                        record_tick(self.store,'qq.'+scope,at=time.time(),receipt=result['runs'])
                    next_in=float(result['after_seconds'])
                except Exception as exc:
                    log.warning('Scheduled QQ source %s unavailable: %s',scope,exc)
                    next_in=self.wakeups.interval

        # Source callbacks are concurrent. A slow native platform or business
        # proof cannot hold another source's accepted/due entries.
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.wakeups.run(),name='scheduler:wakeups')
            for scope in ('private','public'):
                if not self.config.get(f'qq_{scope}_http_socket'):
                    continue
                tasks.create_task(run_qq(scope),name='scheduler:qq.'+scope)
            for name in self.minute_sources:
                tasks.create_task(run_minute(name),name='scheduler:'+name)
