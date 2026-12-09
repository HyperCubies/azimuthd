"""Compile onboarding routes and supervise the existing independent services."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import httpx

from .atomic_config import write_json
from .components import load

PRESETS = {
    'personal': ('Personal Workbench', 'private'),
    'collaboration': ('Collaborator / Light Room', 'semi_public'),
    'community': ('Stateful Public Community', 'public'),
    'fleet': ('Shared-Service Public Fleet', 'public'),
    'frontback': ('Frontback Dual-Layer Workbench', 'public'),
}


def routes_for(args, routing, config, workspace, data):
    """Project scenario policy into the real route schema, not a second router."""
    preset = args.preset
    platforms = routing['platforms']
    public = PRESETS[preset][1] == 'public'
    if public and 'slack' in platforms and (preset != 'frontback' or 'qq' not in platforms):
        raise ValueError('Public isolation is available on QQ; for a Slack back office select both Slack and QQ with frontback.')
    qq = platforms.get('qq')
    if qq is not None:
        ids = args.qq_group_id or []
        if any(not name.isascii() or not name.isdigit() for name in ids + (args.qq_backoffice_group_id or [])):
            raise ValueError('QQ group IDs must contain digits only')
        back = args.qq_backoffice_group_id or []
        owner = args.qq_owner_id or args.owner_user_id
        collaborators = args.qq_collaborator_id or []
        if collaborators and (preset != 'collaboration' or not owner):
            raise ValueError('QQ collaborators require the collaboration preset and a QQ owner.')
        for value in filter(None, (owner, args.qq_bot_id, *collaborators)):
            if not value.isascii() or not value.isdigit():
                raise ValueError('QQ bot, owner and collaborator IDs must be numeric; use --qq-owner-id with Slack.')

        if back and (preset != 'frontback' or set(back) & set(ids)):
            raise ValueError('Back-office groups require frontback and must differ from audience groups')
        if preset == 'frontback' and ids and not back and not ('slack' in platforms and args.slack_channel_id):
            raise ValueError('Choose a private back office with --qq-backoffice-group-id or --slack-channel-id')
        provider = {
            'factory': 'cortex_qq.provider:create_provider',
            'binding_factory': 'cortex_qq.bindings:create_bindings',
            'base_url': f'http://127.0.0.1:{args.qq_gateway_port}',
            'local_gateway': {'port': args.qq_gateway_port},
        }
        for key, value in (('bot_user_id', args.qq_bot_id), ('owner_user_id', owner),
                           ('onebot_token_file', args.onebot_token_file)):
            if value:
                provider[key] = str(Path(value).expanduser().absolute()) if key.endswith('_file') else value
        for key, value in (('onebot_http_url', args.onebot_http_url), ('onebot_ws_url', args.onebot_ws_url)):
            if value:
                provider['local_gateway'][key] = value
        qq['groups'] = {}
        if preset in ('fleet', 'frontback') and args.shared_service:
            routing['defaults'].setdefault('qq', {})['service_packs'] = {'shared': str(Path(args.shared_service).expanduser().resolve())}
        if preset == 'fleet' and ids and not args.shared_service:
            raise ValueError('Choose an existing shared service directory with --shared-service')
        for group in dict.fromkeys([*ids, *back]):
            access = 'private' if group in back else PRESETS[preset][1]
            route = {'access': access, 'announce_tool_reuse': False}
            if access == 'private' and (args.workspace or group in back):
                route['workspace'] = str(workspace)
            if access == 'semi_public' and collaborators:
                route['authorized_senders'] = list(dict.fromkeys([owner, *collaborators]))
            if access == 'public':
                if args.shared_service and preset in ('fleet', 'frontback'):
                    route['service_pack'] = 'shared'
                if preset == 'frontback':
                    # Start with an empty public authority ceiling. Deployment
                    # may opt into individual managed actions after review.
                    route['managed_capabilities'] = {}
                    route['audience_context'] = {'path': str(data / 'audience-behavior'),
                                                 'scope': f'group:{group}', 'common_scope': 'common', 'key': 'guidance'}
            qq['groups'][group] = route
        config.setdefault('providers', {})['qq'] = provider
    if 'slack' in platforms and args.slack_channel_id:
        platforms['slack']['channels'][args.slack_channel_id] = {
            'workspace': str(workspace), 'semi_public': preset == 'collaboration',
            'announce_tool_reuse': False,
        }


@dataclass(frozen=True)
class Component:
    name: str
    depends_on: tuple[str, ...] = ()
    platform: str | None = None
    optional: bool = False
    external: bool = False
    requires_setup: tuple[str, ...] = ()


def compile_plan(config, routes):
    platforms = routes.get('platforms', {})
    platforms = {p: spec for p, spec in platforms.items()
                 if p not in ('qq', 'slack') or p in config.get('providers', {})
                 or spec.get('groups' if p == 'qq' else 'channels')}
    groups = [r for r in (routes.get('qq') or platforms.get('qq', {})).get('groups', {}).values() if r.get("enabled", True)]
    providers = config.get('providers', {})
    # Core's Slack sender captures the token when it constructs the provider.
    # Wait for that local setup, not for the Slack socket to connect.
    core_setup = ('slack-listener',) if 'slack' in platforms else ()
    components = [Component('core', requires_setup=core_setup), Component('workers', ('core',))]
    if config.get('renderer_enabled') is not False or config.get('renderer_url'):
        components.append(Component('renderer', optional=True, external=bool(config.get('renderer_url'))))
    if 'qq' in platforms:
        qq = providers.get('qq', {})
        components.append(Component('qq-gateway', platform='qq', external='local_gateway' not in qq))
        scopes = sorted({'public' if g.get('access', g.get('scope')) == 'public'
                         or g.get('scope') == 'public' else 'private' for g in groups}) or ['private']
        components.extend(Component(f'qq-{scope}', ('core', 'qq-gateway'), platform='qq') for scope in scopes)
    if 'slack' in platforms:
        # Stable source custody must not depend on the updateable host.
        components += [Component('slack-listener', platform='slack'), Component('slack', ('core',), platform='slack')]
    preset = config.get('onboarding_preset', 'personal')
    return {'preset': preset, 'name': PRESETS[preset][0], 'platforms': list(platforms),
            'components': [asdict(component) for component in components]}


UP_MODE = ('Foreground integration runner: exited components are not restarted. '
           'For long-running production use, use systemd units with Restart=on-failure.')


def setup_problem(component, path, config, routes):
    name = component['name']
    platform = component['platform']
    provider = config.get('providers', {}).get(platform, {})
    if platform and (importlib.util.find_spec('cortex_' + platform) is None
                     or importlib.util.find_spec('slack_sdk' if platform == 'slack' else 'websockets') is None):
        return f"Install azimuthd[{platform}] in this environment."
    if platform == 'slack':
        preflight = load('cortex_slack.settings:preflight')
        try:
            preflight(config)
        except (OSError, ValueError, KeyError) as exc:
            return f'Complete the Slack app IDs and token file; rerun doctor. {exc}'
    if platform == 'qq':
        if not provider.get('base_url') or not provider.get('bot_user_id'):
            return 'Set the QQ bot ID and bridge endpoint; see the QQ setup guide.'
        if not provider.get('owner_user_id') and not config.get('qq_owner_user_id'):
            return 'Set the QQ owner ID with --owner-user-id at init.'
        if not any(r.get('enabled', True) for r in routes.get('qq', {}).get('groups', {}).values()):
            return 'Choose a QQ group (azimuthctl qq add-group); the bot must already be a member.'
        # A configured token file is required even when the gateway runs
        # externally. A local tokenless loopback test remains supported.
        local = provider.get('local_gateway', {})
        from .config_guard import check_file
        for field, source in (('onebot_token_file', local.get('onebot_token_file') or provider.get('onebot_token_file')),
                              ('local_gateway.token_file', local.get('token_file'))):
            if not source:
                continue
            try:
                token_path = path.parent / source
                if check_file(token_path, os.geteuid()).st_mode & 0o077:
                    raise ValueError('use mode 0600')
                if not token_path.read_text(encoding='utf-8').strip():
                    raise ValueError('token file is empty')
            except (OSError, ValueError, TypeError):
                return f'QQ {field} is missing, unreadable, empty, or not private. Set a readable mode-0600 token file and rerun doctor.'
        if 'local_gateway' in provider:
            settings = load('cortex_qq.local_gateway:Settings')
            try:
                settings.load(path)
            except (OSError, ValueError, TypeError) as exc:
                return f'Check the OneBot endpoints and bridge token file; rerun doctor. {exc}'
    if name == 'renderer' and not component['external']:
        from .rendering.runtime import inspect, runtime_dir
        if not inspect(runtime_dir(config))['ready']:
            return 'Plain text is available. For rich images, install azimuthd[rendering] and run azimuthctl render setup.'
    return None


def _snapshot(data, name, pid=None):
    from .onboarding import _read
    try:
        record = _read(data / f'{name}-health.json')
        heartbeat = time.time() - float(record['heartbeat'])
        freshness = load('cortex_slack.listener:HEALTH_MAX_AGE_SECONDS') if name == 'slack-listener' else 15
        if pid is not None and record['pid'] != pid:
            return {}
        if type(record['pid']) is not int or record['pid'] <= 0:
            return {}
        os.kill(record['pid'], 0)
        return {**record, "fresh": 0 <= heartbeat <= freshness}
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return {}


def _health(url):
    try:
        with httpx.Client(trust_env=False, timeout=0.75) as client:
            response = client.get(url.rstrip('/') + '/health')
            response.raise_for_status()
            value = response.json()
            return value if isinstance(value, dict) else {}
    except (httpx.HTTPError, ValueError):
        return {}


def _receipts(db, platform, channels, since):
    if not db.is_file() or not channels:
        return set()
    marks = ','.join('?' for _ in channels)
    # Providers may return a single native ID or a positive readback for every
    # native segment (QQ message_id, Slack ts). A queue ACK proves neither.
    query = f'''SELECT DISTINCT json_extract(d.target,'$.channel') FROM deliveries d
        WHERE d.state='delivered' AND d.created >= ?
          AND json_extract(d.target,'$.platform')=?
          AND json_extract(d.target,'$.channel') IN ({marks})
          AND EXISTS (SELECT 1 FROM delivery_parts p WHERE p.delivery_id=d.delivery_id)
          AND NOT EXISTS (SELECT 1 FROM delivery_parts p WHERE p.delivery_id=d.delivery_id AND
              (p.state!='delivered' OR coalesce(json_extract(p.receipt,'$.confirmed'),0)!=1
              OR (coalesce(json_extract(p.receipt,'$.message_id'),json_extract(p.receipt,'$.ts'),'')=''
                  AND (coalesce(json_array_length(p.receipt,'$.messages'),0)=0
                       OR EXISTS (SELECT 1 FROM json_each(p.receipt,'$.messages') m
                           WHERE coalesce(json_extract(m.value,'$.message_id'),json_extract(m.value,'$.ts'),'')='')))))
        '''
    try:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as conn:
            return {r[0] for r in conn.execute(query, (since, platform, *channels))}
    except sqlite3.Error:
        return set()


def observe(path, config, routes, plan, *, supervised=None, since=None):
    from .onboarding import runtime_paths, _read
    from .rendering.runtime import healthy, managed_url

    data, _, _ = runtime_paths(path, config)
    config = {**config, 'data_dir': str(data)}
    providers = config.get('providers', {})
    try:
        if since is None:
            since = _read(data / 'startup-run.json')['started_at']
        if type(since) not in (int, float) or not math.isfinite(since) or since <= 0:
            since = None
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        since = None
    problems = {c['name']: setup_problem(c, path, config, routes) for c in plan['components']}
    rows = []
    for component in plan['components']:
        name, platform = component['name'], component['platform']
        process = (supervised or {}).get(name)
        pid = process.pid if process and process.poll() is None else None
        issue = problems[name]
        actionable = bool(issue)
        awaiting_setup = [n for n in component['requires_setup'] if problems.get(n)]
        if not issue and awaiting_setup and not pid:
            issue = 'Waiting for setup: ' + ', '.join(awaiting_setup) + '.'
        state = {}
        if issue and not pid:
            ready = False
        elif name == 'core':
            state = _health(config.get('api_url') or config.get('api_base_url') or 'http://127.0.0.1:18184')
            ready = state.get('ok') is True and (supervised is None or pid is not None and state.get('pid') == pid)
        elif name == 'qq-gateway':
            state = _health(providers.get('qq', {}).get('base_url', 'http://127.0.0.1:9088'))
            ready = state.get('status') == 'ok' and (component['external'] or supervised is None or pid is not None and state.get('pid') == pid)
        elif name.startswith('qq-'):
            scope = name.split('-')[1]
            bind = config.get(f'qq_{scope}_bind', f"127.0.0.1:{18185 if scope == 'private' else 18186}")
            state = _health('http://' + bind)
            ready = state.get('status') == 'ok' and (supervised is None or pid is not None and state.get('pid') == pid)
        elif name == 'renderer':
            url = config.get('renderer_url') if component['external'] else managed_url(config)
            ready = bool(url and healthy(url, local=not component['external'])) and (
                supervised is None or component['external'] or pid is not None)
        else:
            state = _snapshot(data, name, pid) if supervised is None or pid is not None else {}
            ready = bool(state.get('fresh') and (
                state.get('running') or name == 'slack' and not state.get('failed_loops')))
        if process and process.poll() is not None:
            issue = f'Process exited ({process.returncode}); up will not restart it. Inspect startup-logs/{name}.log.'
            actionable = True
        connected = None
        if name == 'qq-gateway':
            connected = ready and state.get('onebot_ws_connected') is True
        if name == 'slack-listener':
            connected = ready and state.get('socket_connected') is True
        if connected is False and (pid or ready or state.get('pid')) and not issue:
            issue = ('Check the OneBot HTTP/forward WebSocket addresses and bridge authentication.' if platform == 'qq'
                     else 'Check Slack Socket Mode, network and credentials; the listener can reconnect.')
        if not ready and not issue:
            issue = f'{name} not ready; run azimuthctl up or inspect startup-logs/{name}.log.'
        rows.append({'component': name, 'pid': pid or state.get('pid'), 'process_started': bool(pid or state.get('pid') or ready),
                     'ready': bool(ready), 'platform_connected': connected, 'optional': component['optional'],
                     'next_step': issue, 'actionable': actionable, 'setup_ready': not problems[name] and not awaiting_setup})
    targets = {'qq': routes.get('qq', {}).get('groups', {}),
               'slack': routes.get('slack', {}).get('channels', {}),
               **{p: {'local': {}} for p in ('mock', 'cli') if p in routes.get('platforms', {})}}
    db = path.parent / (config.get('db') or config.get('db_path') or data / 'core.sqlite3')
    platform_states = {}
    for platform in plan.get('platforms', []):
        relevant = [r for c, r in zip(plan['components'], rows, strict=True) if c['platform'] == platform]
        connected = next((r['platform_connected'] for r in relevant if r['platform_connected'] is not None), None)
        channels = sorted(str(k) for k, v in targets.get(platform, {}).items() if v.get('enabled', True))
        verified = _receipts(db, platform, channels, since) if since is not None else set()
        platform_states[platform] = dict(
            process_started=all(r['process_started'] for r in [*rows[:2], *relevant]),
            platform_connected=connected,
            delivery_verified=bool(channels) and all(c in verified for c in channels),
            delivery_by_channel={c: c in verified for c in channels},
        )
    first = first_failure(rows)
    return {'components': rows, 'platform_states': platform_states, 'first_failure': first}


def first_failure(rows):
    pending = [r for r in rows if r['next_step'] and not r['optional']]
    return next((r for r in pending if r['actionable']), pending[0] if pending else None)


def _command(name, path):
    if name == 'qq-gateway':
        command = ('cortex_qq.local_gateway',)
    elif name == 'slack-listener':
        command = ('cortex_input.daemon', 'slack')
    elif name == 'renderer':
        command = ('cortex.cli', 'render', 'serve')
    else:
        command = ('cortex.runtime.daemon', 'message' if name == 'core' else name)
    return [sys.executable, '-m', *command, '--config', str(path)]


def _print_status(report):
    for platform, info in report['platform_states'].items():
        connected = info['platform_connected']
        yes_no = lambda v: 'yes' if v else 'no'
        print(f'{platform}: process started={yes_no(info["process_started"])}; '
              f'platform connected={"n/a" if connected is None else yes_no(connected)}; '
              f'delivery verified={yes_no(info["delivery_verified"])}', flush=True)
    if first := report['first_failure']:
        print(f'{first["component"]}: {first["next_step"]}', flush=True)
    for item in report['components']:
        if item['optional'] and item['next_step']:
            print(f'{item["component"]}: {item["next_step"]}', flush=True)


def up(args):
    from .onboarding import config_path, _read, runtime_paths
    from .routes import validate_routes_payload

    path = config_path(args.config)
    cfg = _read(path)
    data, route_path, _ = runtime_paths(path, cfg)
    cfg = {**cfg, 'state_dir': str(data), 'data_dir': str(data)}
    routes = validate_routes_payload(_read(route_path), root=cfg)
    plan = compile_plan(cfg, routes)
    if args.plan:
        return {'startup_plan': plan}
    if not cfg.get('onboarding_preset'):
        raise ValueError('up expects an installation created by azimuthctl init; keep existing deployments under their current service manager.')
    if cfg.get('checkout'):
        raise ValueError('up manages installed packages; keep checkout deployments under their current service manager')
    from .config_guard import check_file, require_service_user
    uid = require_service_user(data)
    if data.stat().st_mode & 0o022:
        raise ValueError('data directory is group- or world-writable')
    for file in (path, route_path):
        check_file(file, uid)
    children, retired, previous = {}, set(), None
    since = time.time()
    logs = data / 'startup-logs'
    logs.mkdir(mode=0o700, exist_ok=True)
    if logs.is_symlink() or logs.stat().st_mode & 0o077:
        raise ValueError('startup-logs must be a private directory')
    with (data / 'startup.lock').open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('azimuthctl up already manages this installation') from None
        old_handler = signal.getsignal(signal.SIGTERM)
        def terminate(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, terminate)
        try:
            print(UP_MODE, file=sys.stderr, flush=True)
            write_json(data / 'startup-run.json', {'started_at': since, 'pid': os.getpid()})
            while True:
                report = observe(path, cfg, routes, plan, supervised=children, since=since)
                rows = {r['component']: r for r in report['components']}
                ready = {name for name, row in rows.items() if row['ready']}
                for component in plan['components']:
                    name = component['name']
                    if component['external'] or name in children or name in retired or not set(component['depends_on']) <= ready:
                        continue
                    if not rows[name]['setup_ready']:
                        continue
                    # Do not attach to or replace an independently started service.
                    existing = observe(path, cfg, routes,
                                       {'components': [{**component, 'requires_setup': ()}]},
                                       since=since)['components'][0]
                    if existing['ready']:
                        retired.add(name)
                        continue
                    fd = os.open(logs / f'{name}.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, 'ab') as log:
                        children[name] = subprocess.Popen(_command(name, path), start_new_session=True,
                                                          stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                for row in report['components']:
                    name = row['component']
                    if (name in children and children[name].poll() is not None
                            and (previous is None or not any(
                                r['component'] == name and r['next_step'] == row['next_step']
                                for r in previous['components']))):
                        print(f'{name}: {row["next_step"]}', file=sys.stderr, flush=True)
                    if row['component'] in retired:
                        row['next_step'] = 'Already running outside this supervisor; stop it there before using up.'
                        row['actionable'] = True
                report['first_failure'] = first_failure(report['components'])
                if previous != report:
                    if args.json:
                        print(json.dumps(report, ensure_ascii=False), flush=True)
                    else:
                        _print_status(report)
                    previous = report
                if children and all(p.poll() is not None for p in children.values()) and not ready:
                    return {'status': 'failed', **report}
                time.sleep(1)
        except KeyboardInterrupt:
            return None
        finally:
            signal.signal(signal.SIGTERM, old_handler)
            for p in reversed(tuple(children.values())):
                if p.poll() is None:
                    p.terminate()
            deadline = time.monotonic() + 12
            for p in children.values():
                try:
                    p.wait(timeout=max(0.1, deadline-time.monotonic()))
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
