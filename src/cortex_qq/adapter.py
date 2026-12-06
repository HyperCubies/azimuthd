"""Lazy business hooks for this platform."""
from cortex.platform_registry import PlatformAdapter


def recurring(spec, now):
    from cortex_qq.random_schedule_manager import tick_files
    slots=tick_files(spec['config'],spec['state'],at=now)['slots']
    return {kind:{k:v for k,v in slot.items() if k in ('phase','due','date')}
            for kind,slot in slots.items()}


def continuation(path):
    from .native_roots import workspace_continuations
    return workspace_continuations(path)


ADAPTER = PlatformAdapter('qq', continuation=continuation,
                         ticks={'recurring.recurrence': ('recurring', recurring)})
