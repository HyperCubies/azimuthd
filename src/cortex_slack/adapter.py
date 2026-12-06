"""Lazy business hooks for this platform."""
from cortex.platform_registry import PlatformAdapter


def slack(spec, now):
    from cortex_slack.automation.scheduled_tasks import STATE, tick
    health = tick(runtime=spec['runtime'], state=spec.get('state',STATE), now=now, cron=True)
    if not health['scheduler_ready']:
        raise RuntimeError('slack schedule admission failed: '+str(health.get('last_error')))
    job=health.get('latest_job') or {}
    return {k:health[k] for k in ('slot','admission','event_id') if k in health} | {
        'latest':{k:job[k] for k in ('event_id','status','final_delivery') if k in job}}


def bind_root(*args):
    from .forks import bind_root as bind
    return bind(*args)


def bindings(*args, **kwargs):
    from .bindings import SlackBindings
    return SlackBindings(*args, **kwargs)


ADAPTER = PlatformAdapter('slack', bind_root=bind_root, integration_bindings=bindings,
                         ticks={'slack.calendar': ('slack', slack)})
