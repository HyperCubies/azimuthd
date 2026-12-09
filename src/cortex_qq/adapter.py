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


def normalize_route(*args, **kwargs):
    from .configuration import normalize_route as normalize
    return normalize(*args, **kwargs)


def check_route(route, root):
    from .configuration import parse_route
    return parse_route(route, root)


def discover_routes(root):
    import httpx
    from .endpoints import gateway_url
    service = root.get('providers', {}).get('qq', {})
    url = (service.get('base_url') or gateway_url()).rstrip('/')
    headers = {}
    token_file = service.get('credential_file') or (service.get('local_gateway') or {}).get('token_file')
    if token_file:
        from pathlib import Path
        headers['Authorization'] = 'Bearer ' + Path(token_file).read_text().strip()
    response = httpx.get(url+'/api/groups', headers=headers, timeout=10)
    if response.status_code != 200:
        raise ValueError(f'QQ gateway /api/groups returned HTTP {response.status_code}')
    rows = response.json().get('groups')
    if not isinstance(rows, dict):
        raise ValueError('invalid QQ gateway groups response')
    return rows


def mount_task_controls(*args):
    from .task_controls import mount
    return mount(*args)


def configure_route(*args, **kwargs):
    from .group_routes import candidate
    return candidate(*args, **kwargs)


def display_references(url, label, audience):
    from urllib.parse import urlsplit
    from cortex.egress.audience import Reference
    try:
        address = urlsplit(url)
    except ValueError:
        return None
    if address.hostname == 'app.slack.com' and address.path.startswith(('/archives/', '/client/')):
        return Reference('restricted_workspace_link', url, label)
    return None


ADAPTER = PlatformAdapter('qq', continuation=continuation, normalize_route=normalize_route,
                         check_route=check_route, discover_routes=discover_routes,
                         configure_route=configure_route,
                         mount_task_controls=mount_task_controls,
                         display_references=display_references,
                         ticks={'recurring.recurrence': ('recurring', recurring)})
