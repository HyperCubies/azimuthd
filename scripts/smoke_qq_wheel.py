#!/usr/bin/env python3
"""Run the documented installed QQ topology against loopback OneBot and Codex peers."""
import argparse
import asyncio
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
import httpx
import uvicorn

BOT, OWNER = 100000001, 100000002
PRIVATE, PUBLIC, AZ_LIKE = 100000011, 100000021, 100000022


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


async def until(check, label, seconds=20):
    try:
        async with asyncio.timeout(seconds):
            while not (result := await check()):
                await asyncio.sleep(.1)
            return result
    except TimeoutError as exc:
        raise AssertionError(f'timed out: {label}') from exc


async def run(root, fixture):
    bindir = Path(sys.executable).parent
    state, home = root / 'qq-state', root / 'home'
    home.mkdir(mode=0o700)
    config = state / 'config.json'
    env = {'PATH': f'{bindir}:/usr/bin:/bin', 'HOME': str(home),
           'CORTEX_CONFIG': str(config), 'CORTEX_DATA_DIR': str(state),
           'AZIMUTHD_NO_UPDATE_CHECK': '1', 'PYTHONUNBUFFERED': '1',
           'CONTROLLER_EXECUTION_BUDGET_FILE': str(root / 'absent-budget.json')}
    executable = root / 'codex'
    executable.write_text(f'#!{sys.executable}\n' + fixture.read_text())
    executable.chmod(0o700)
    assert sys.prefix != sys.base_prefix
    assert importlib.util.find_spec('infra_incidents_sdk') is None
    assert not any((p / '.git').exists() for p in (root, *root.parents))

    ports = set()
    while len(ports) < 5:
        ports.add(port())
    bridge_port, gateway_port, core_port, private_port, public_port = sorted(ports)
    api = f'http://127.0.0.1:{core_port}'
    gateway = f'http://127.0.0.1:{gateway_port}'
    bc = f'http://127.0.0.1:{bridge_port}'
    app = FastAPI()
    wire = asyncio.Queue()
    bridge_closing = asyncio.Event()
    outbound = []

    def event(mid, group, parts, *, sent=False, timestamp=None):
        actor = BOT if sent else OWNER
        return {'post_type': 'message_sent' if sent else 'message', 'message_type': 'group',
                'time': int(time.time()) if timestamp is None else timestamp, 'message_id': mid,
                'group_id': group, 'self_id': BOT, 'user_id': actor,
                'sender': {'user_id': actor, 'nickname': 'fixture', 'role': 'owner' if not sent else 'member'},
                'message': parts}

    @app.websocket('/')
    async def ws(conn: WebSocket):
        await conn.accept()
        try:
            await conn.send_json({'post_type': 'meta_event', 'meta_event_type': 'heartbeat', 'self_id': BOT})
            # Stop every connection, including a reconnect during teardown.
            closing = asyncio.create_task(bridge_closing.wait())
            pending = None
            try:
                while not bridge_closing.is_set():
                    pending = asyncio.create_task(wire.get())
                    done, _ = await asyncio.wait((pending, closing), return_when=asyncio.FIRST_COMPLETED)
                    if closing in done:
                        break
                    await conn.send_json(pending.result())
                await conn.close()
            finally:
                closing.cancel()
                if pending is not None:
                    pending.cancel()
                await asyncio.gather(*(task for task in (closing, pending) if task is not None),
                                     return_exceptions=True)
        except WebSocketDisconnect:
            pass

    @app.post('/{action}')
    async def onebot(action: str, request: Request):
        params = await request.json()
        if action == 'send_group_msg':
            mid = 1000 + len(outbound)
            sent = event(mid, params['group_id'], params['message'], sent=True)
            outbound.append(sent)
            # The first send deliberately has no self echo: the HTTP action
            # receipt alone is sufficient to index what the bridge accepted.
            if len(outbound) > 1:
                await wire.put(sent)
                await wire.put(sent)
            data = {'message_id': mid}
        elif action == 'get_group_list':
            data = [{'group_id': v, 'group_name': str(v)} for v in (PRIVATE, PUBLIC, AZ_LIKE)]
        elif action == 'get_group_member_info':
            data = {'role': 'owner'}
        elif action == 'get_login_info':
            data = {'user_id': BOT}
        elif action == 'set_msg_emoji_like':
            data = {}
        else:
            return {'status': 'failed', 'retcode': 100, 'data': None}
        return {'status': 'ok', 'retcode': 0, 'data': data}

    bridge = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=bridge_port,
                                          log_level='warning', lifespan='off'))
    bridge_task = asyncio.create_task(bridge.serve())
    procs = []

    def cli(*args):
        return subprocess.check_output([str(bindir / 'azimuthctl'), *args], cwd=root, env=env, text=True)

    def start(exe, *args):
        name = args[0] if exe == 'azimuthctl' else exe
        with (root / (name + '.log')).open('wb') as log:
            proc = subprocess.Popen([str(bindir / exe), *args], stdout=log, stderr=log, cwd=root, env=env)
        procs.append((name, proc))

    def query(database, sql, params=()):
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, params)]

    try:
        initialized = json.loads(cli('init', '--data-dir', str(state), '--platform', 'qq',
                                     '--harness', 'codex', '--api-url', api, '--json'))
        save(root / 'init.json', initialized)
        cfg = json.loads(config.read_text())
        assert 'checkout' not in cfg
        cfg.update(codex_executable=str(executable), qq_private_bind=f'127.0.0.1:{private_port}',
                   qq_public_bind=f'127.0.0.1:{public_port}', worker_idle_seconds=2)
        cfg['providers'] = {'qq': {'base_url': gateway, 'bot_user_id': str(BOT), 'owner_user_id': str(OWNER),
                                   'factory': 'cortex_qq.provider:create_provider',
                                   'binding_factory': 'cortex_qq.bindings:create_bindings',
                                   'local_gateway': {'port': gateway_port, 'onebot_http_url': bc,
                                                     'onebot_ws_url': f'ws://127.0.0.1:{bridge_port}/'}}}
        save(config, cfg)
        routes = state / 'routes.json'
        route_doc = json.loads(routes.read_text())
        route_doc['platforms']['qq']['groups'] = {
            str(PRIVATE): {'name': 'research', 'access': 'private', 'authorized_senders': [str(OWNER)]},
            str(PUBLIC): {'access': 'public'}, str(AZ_LIKE): {'preset': 'az_like'},
        }
        save(routes, route_doc)
        assert not list(state.rglob('history.sqlite3'))
        update = json.loads(cli('update', '--config', str(config), '--status', '--json'))
        save(root / 'update-status.json', update)
        assert update['install_method'] == 'venv', update
        for cmd in ('send', 'watch', 'memory', 'context'):
            cli(cmd, '--help')
        subprocess.check_call([str(bindir / 'azimuth-task'), '--help'], cwd=root, env=env,
                              stdout=subprocess.DEVNULL)
        async with httpx.AsyncClient(trust_env=False, timeout=1) as http:
            async def get(url, path='/health'):
                for name, proc in procs:
                    if proc.poll() is not None:
                        raise RuntimeError(f'{name} exited {proc.returncode}: see {root / (name + ".log")}')
                try:
                    response = await http.get(url + path)
                    if response.is_success:
                        return response.json()
                except httpx.HTTPError:
                    pass

            async def connected():
                status = await get(gateway)
                return status if status and status['onebot_ws_connected'] else None

            opt = ['--config', str(config)]
            start('azimuth-qq-gateway', *opt)
            gateway_health = await until(connected, 'gateway WS connected')
            start('azimuthctl', 'service', *opt)
            core_health = await until(lambda: get(api), 'Core health')
            start('azimuthctl', 'workers', *opt)
            start('azimuthctl', 'qq-private', *opt)
            start('azimuthctl', 'qq-public', *opt)
            health = {'gateway': gateway_health, 'core': core_health}
            for name, p in [('private', private_port), ('public', public_port)]:
                health[name] = await until(lambda: get(f'http://127.0.0.1:{p}'), f'{name} host health')
            assert health['private']['status'] == health['public']['status'] == 'ok', health
            save(root / 'health.json', health)

            async def confirmed(count):
                if len(outbound) < count:
                    return
                parts = query(state / 'core.sqlite3', '''
                   SELECT d.state AS delivery, p.state AS part, p.receipt
                     FROM deliveries d JOIN delivery_parts p USING (delivery_id)
                     ORDER BY d.created, p.ordinal''')
                if len(parts) >= count and all(r['part'] == 'delivered' and json.loads(r['receipt']).get('confirmed') is True for r in parts):
                    return parts

            async def inject(mid, group, text, *, reply=None, mention=False):
                parts = ([{'type': 'reply', 'data': {'id': str(reply)}}] if reply else [])
                if mention:
                    parts.append({'type': 'at', 'data': {'qq': str(BOT)}})
                parts.append({'type': 'text', 'data': {'text': text}})
                await wire.put(event(mid, group, parts))

            await inject(101, PRIVATE, '!help')
            await until(lambda: confirmed(1), '!help confirmed')
            await inject(102, PRIVATE, 'perform the isolated test task')
            await until(lambda: confirmed(2), 'ordinary turn confirmed')
            assert any('SCOPE_OK' in str(s['message']) for s in outbound), outbound
            for group in (PUBLIC, AZ_LIKE):
                count = len(outbound)
                await inject(group + 100, group, 'first public task', mention=True)
                await until(lambda: confirmed(count + 1), f'{group} mention confirmed')
                mid = outbound[count]['message_id']
                await inject(group + 200, group, 'continue same session', reply=mid)
                await until(lambda: confirmed(count + 2), f'{group} quote-only continuation confirmed')
                rows = query(state / 'core.sqlite3',
                             'SELECT session_id FROM inbox WHERE source_key IN (?,?)',
                             (f'qq:{group}:{group+100}', f'qq:{group}:{group+200}'))
                assert len(rows) == 2 and rows[0] == rows[1], rows

            receipts = await until(lambda: confirmed(6), 'all six sends confirmed')
            await asyncio.sleep(1)
            assert len(outbound) == 6, outbound
            inbox = query(state / 'core.sqlite3', "SELECT source_key FROM inbox WHERE source_key LIKE 'qq:%'")
            assert len(inbox) == 6, inbox
            history = query(state / 'qq-gateway' / 'gateway.sqlite3',
                            'SELECT chat, mid, archive FROM messages WHERE archive=1 ORDER BY position')
            assert sorted(int(row['mid']) for row in history) == sorted(msg['message_id'] for msg in outbound), history
            save(root / 'evidence.json', {'outbound': outbound, 'receipts': receipts,
                                         'inbox': inbox, 'gateway_history': history})
    finally:
        workers = state / 'core.sqlite3'
        for _, proc in reversed(procs):
            if proc.poll() is None:
                proc.terminate()
        for _, proc in reversed(procs):
            try:
                await asyncio.to_thread(proc.wait, 8)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait)
        if workers.exists():
            try:
                rows = query(workers, 'SELECT pid FROM runtime_owners')
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                pid = row['pid']
                try:
                    raw = (Path('/proc') / str(pid) / 'environ').read_bytes().split(b'\0')
                    if os.fsencode(f'CORTEX_CONFIG={config}') in raw:
                        os.killpg(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except FileNotFoundError:
                    pass
        bridge_closing.set()
        bridge.should_exit = True
        await asyncio.wait_for(bridge_task, 5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='fresh non-checkout directory for evidence')
    parser.add_argument('fixture', type=Path, help='scope_app_server.py from the test fixtures')
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(mode=0o700)
    asyncio.run(run(root, args.fixture.resolve()))
