"""Portable setup and read-only diagnostics (no service start or login)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
from urllib.parse import urlsplit

import httpx
import yaml

from . import __version__
from .atomic_config import write_json
from .config_guard import check_file, config_lock, require_service_user
from .instructions.policy_packs import resolve_policy_packs
from .paths import resolve_cortex_config_path, resolve_dsh_executable
from .routes import validate_routes_payload

API_URL = 'http://127.0.0.1:18184'
PLATFORMS = ('mock', 'cli', 'slack', 'qq')
HARNESSES = ('mock', 'dsh', 'codex', 'agy')


def _absolute(path):
    return Path(os.path.abspath(Path(path).expanduser()))


def _read(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path.name} must contain a JSON object')
    return value


def config_path(explicit=None):
    path = resolve_cortex_config_path(explicit)
    if not explicit and not path.exists() and not any(
        os.environ.get(k) for k in ('CORTEX_CONFIG', 'CORTEX_DATA_DIR', 'CORTEX_STATE_DIR')
    ):
        local = Path('cortex-data/config.json')
        if local.is_file():
            path = local
    return _absolute(path)


def runtime_paths(path, config):
    def resolve(value):
        return _absolute(path.parent / value)

    data = resolve(config.get('data_dir') or config.get('state_dir') or path.parent)
    routes = resolve(config.get('routes_path') or config.get('routes_file') or data / 'routes.json')
    dreaming = resolve(config['dreaming_config']) if config.get('dreaming_config') else None
    return data, routes, dreaming


def _url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.query or parsed.fragment):
        raise ValueError('expected an HTTP(S) API URL without credentials, query or fragment')
    _ = parsed.port
    return url.rstrip('/')


def _selection(values):
    if not values:
        return 'default'
    values = list(dict.fromkeys(values))
    if len(values) == 1 and values[0] in ('default', 'all', 'none'):
        return values[0]
    if any(v in ('default', 'all', 'none') for v in values):
        raise ValueError('use all, default or none alone, or pass a list of pack IDs')
    resolve_policy_packs({'policy_packs': values})
    return values


def initialize(args):
    data = _absolute(args.data_dir or os.environ.get('CORTEX_DATA_DIR') or './cortex-data')
    workspace = _absolute(args.workspace or data / 'workspace')
    path, routes = data / 'config.json', data / 'routes.json'
    dream = data / 'dreaming.json' if args.enable_dreaming else None
    platforms = list(dict.fromkeys(args.platform or ['mock']))
    harness = args.harness or ('dsh' if args.dsh_executable else 'mock')
    dsh = args.dsh_executable or shutil.which(resolve_dsh_executable())
    if dsh and os.sep in dsh:
        dsh = str(_absolute(dsh))
    policy = _selection(args.policy_pack)
    api = _url(args.api_url)
    parsed = urlsplit(api)
    db = str(data / 'core.sqlite3')
    config = {
        'data_dir': str(data), 'db': db, 'routes_path': str(routes), 'api_url': api,
        'preferred_harness': harness, 'harnesses': {harness: {}},
        # Compatibility with the existing Core service configuration.
        'state_dir': str(data), 'db_path': db, 'routes_file': str(routes),
        'api_base_url': api,
        'admin_token_file': str(data / 'admin.token'),
        'host': '127.0.0.1',
        'port': (parsed.port or 80) if parsed.scheme == 'http' and parsed.hostname == '127.0.0.1' else 18184,
    }
    if dsh:
        config['dsh_executable'] = dsh
        config['harnesses']['dsh'] = {'executable': dsh}
    if dream:
        config['dreaming_config'] = str(dream)
    routing = {
        'schema_version': 2,
        'defaults': {'workspace': str(workspace), 'policy_packs': policy, 'preferred_harness': harness},
        'platforms': {
            p: ({'routes': {'local': {'workspace': str(workspace)}}}
                if p in ('mock', 'cli') else {'channels' if p == 'slack' else 'groups': {}})
            for p in platforms
        },
    }
    validate_routes_payload(routing)
    files = {routes: routing, path: config}
    if dream:
        # Enabling the subsystem does not schedule a job without an explicit source.
        files = {dream: {'jobs': []}, **files}
    def preflight():
        if data.is_symlink() or (data.exists() and not data.is_dir()):
            raise ValueError('data directory must be a real directory')
        if data.exists():
            uid = require_service_user(data)
            if stat.S_IMODE(data.stat().st_mode) != 0o700 and any(data.iterdir()):
                raise ValueError('existing nonempty data directory must have mode 0700')
            for file in files:
                if file.exists() or file.is_symlink():
                    if not args.force:
                        raise FileExistsError(f'{file} exists; use --force to replace generated files')
                    check_file(file, uid)
        if workspace.exists() and not workspace.is_dir():
            raise ValueError('workspace must be a directory')

    if not args.dry_run:
        preflight()
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        data.chmod(0o700)
        with config_lock(path):
            preflight()
            workspace.mkdir(parents=True, exist_ok=True)
            from .events.registration import ensure_credential
            ensure_credential(data / 'admin.token', require_service_user(data))
            for file, content in files.items():
                if file.exists():
                    file.chmod(0o600)
                write_json(file, content)
                file.chmod(0o600)
    opt = '--config ' + shlex.quote(str(path))
    next_steps = [f'cortexctl doctor {opt}']
    if set(platforms) & {'mock', 'cli'}:
        command = f'cortexctl chat {opt}'
        next_steps.append(command + (' --harness mock' if harness not in ('mock', 'dsh') else '') + ' --once ping')
    return {
        'ok': True, 'dry_run': args.dry_run, 'data_dir': str(data), 'config_path': str(path),
        'routes_path': str(routes), 'dreaming_config_path': str(dream) if dream else None,
        'workspace': str(workspace), 'preferred_harness': harness, 'dsh_executable': dsh,
        'platforms': platforms, 'policy_packs': policy, 'dreaming_enabled': bool(dream),
        'created_files': [] if args.dry_run else [str(p) for p in files],
        'next_steps': next_steps,
    }


def diagnose(args):
    path = config_path(args.config)
    checks = []

    def add(id, status, detail):
        checks.append(dict(id=id, status=status, detail=str(detail)))

    def check(id, fn):
        try:
            detail = fn()
        except (OSError, RuntimeError, ValueError, TypeError, yaml.YAMLError) as exc:
            add(id, 'fail', exc)
        else:
            add(id, 'pass', detail)

    def unavailable(id):
        add(id, 'warn', 'requires a readable configuration')

    add('python_version', 'pass' if sys.version_info >= (3, 11) else 'fail', sys.version.split()[0])
    cfg, data, preferred = None, None, None
    platforms = []
    try:
        cfg = _read(path)
        data, routes, dream = runtime_paths(path, cfg)
        preferred = getattr(args, 'harness', None) or cfg.get('preferred_harness') or 'mock'
        add('config_file', 'pass', path)
    except (OSError, ValueError, TypeError) as exc:
        cfg = None
        add('config_file', 'fail', exc)

    raw_api = args.api_url or (cfg or {}).get('api_url') or (cfg or {}).get('api_base_url') or API_URL
    api, reachable = str(raw_api), False
    try:
        api = _url(api)
        with httpx.Client(trust_env=False, timeout=2) as client:
            response = client.get(api + '/health')
        reachable = True
        health = response.json()
        healthy = response.is_success and isinstance(health, dict) and health.get('ok') is True
        add('api_health', 'pass' if healthy else 'fail', f'HTTP {response.status_code}; ok={healthy}')
    except httpx.TransportError:
        add('api_health', 'warn', 'API did not respond (allowed for offline CLI use)')
    except (ValueError, TypeError, httpx.InvalidURL):
        add('api_health', 'fail', 'invalid API URL or health response')

    if cfg is None:
        for id in ('config_permissions', 'routes_schema', 'harness_executable', 'policy_packs', 'dreaming_config'):
            unavailable(id)
    else:
        def permissions():
            uid = require_service_user(data)
            if data.stat().st_mode & 0o022:
                raise ValueError('data directory is group- or world-writable')
            for file in (path, routes, dream):
                if file:
                    check_file(file, uid)
            return 'service owner and configuration write permissions verified'

        def read_routes():
            raw = _read(routes)
            value = validate_routes_payload(raw)
            platforms.extend(dict.fromkeys((*raw.get('platforms', {}), *(p for p in ('slack', 'qq') if p in raw))))
            return value

        route_data = None
        check('config_permissions', permissions)
        try:
            route_data = read_routes()
            add('routes_schema', 'pass', f'schema {route_data["schema_version"]}')
        except (OSError, ValueError, TypeError) as exc:
            add('routes_schema', 'fail', exc)

        def harness():
            from .paths import resolve_agy_executable, resolve_codex_executable
            resolvers = {'dsh': resolve_dsh_executable, 'codex': resolve_codex_executable, 'agy': resolve_agy_executable}
            if preferred == 'mock':
                return 'built-in mock harness'
            if preferred not in resolvers:
                raise ValueError(f'unsupported harness: {preferred}')
            spec = (cfg.get('harnesses') or {}).get(preferred) or {}
            command = spec.get('executable') or resolvers[preferred](cfg)
            if not shutil.which(command):
                raise ValueError(f'{preferred} executable is not on PATH or is not executable: {command}')
            return command

        check('harness_executable', harness)
        if preferred == 'dsh':
            def dsh_credentials():
                from cortex_harness.common import load_env_value
                from cortex_harness.dsh_provider import configured_key_file, provider, route_provider
                route = (cfg.get('harnesses') or {}).get('dsh') or {}
                effective = {**cfg, **(route_data or {}).get('defaults', {})}
                spec = provider(route_provider(effective), effective)
                env = {**os.environ, **(effective.get('environment') or {}), **(route.get('environment') or {})}
                file = configured_key_file(spec, effective) or spec.default_key_file
                if env.get(spec.api_key_env, '').strip() or load_env_value(file, spec.api_key_env):
                    return f'{spec.api_key_env} is configured (not tested against the endpoint)'
                raise ValueError(f'DSH headless mode needs {spec.api_key_env}; web login alone is not enough. '
                                 f'Set {spec.api_key_env} in the service environment'
                                 + (f' or add {spec.api_key_env}=... to {file} (mode 0600).' if file else '.'))
            check('dsh_credentials', dsh_credentials)

        from cortex_harness.custom_provider import cleartext_diagnostics
        def provider_warnings(node, inherited):
            effective = {**inherited, **node}
            env = {**os.environ, **(effective.get('environment') or {})}
            for warning in cleartext_diagnostics(effective, env):
                yield warning
            for key, value in node.items():
                if key not in {'environment', 'custom_providers'} and isinstance(value, dict):
                    yield from provider_warnings(value, effective)
        try:
            for warning in dict.fromkeys(provider_warnings(route_data or {}, cfg)):
                add('custom_provider_transport', 'warn', warning)
        except (OSError, TypeError, ValueError):
            add('custom_provider_transport', 'warn', 'Could not inspect a custom provider definition')

        if route_data is None:
            add('policy_packs', 'warn', 'requires a valid routes file')
        else:
            def packs():
                from .instructions.policy_packs import render_policy_packs

                def inspect(route):
                    if isinstance(route, dict):
                        if 'policy_packs' in route:
                            render_policy_packs(resolve_policy_packs(route))
                        for key, value in route.items():
                            if key != 'policy_packs':
                                inspect(value)

                inspect(route_data)
                return 'route policy selections resolve to bundled packs'

            check('policy_packs', packs)
        if dream:
            from .dreaming.schema import DreamConfig
            check('dreaming_config', lambda: f'{len(DreamConfig.load(dream).jobs)} configured jobs')
        else:
            add('dreaming_config', 'pass', 'not configured (optional)')

    order = ('python_version', 'config_file', 'config_permissions', 'routes_schema', 'harness_executable',
             'dsh_credentials', 'custom_provider_transport', 'api_health', 'policy_packs', 'dreaming_config')
    checks.sort(key=lambda c: order.index(c['id']))
    return dict(ok=all(c['status'] != 'fail' for c in checks), version=__version__,
                config_path=str(path), data_dir=str(data) if data else None, api_url=api,
                api_reachable=reachable, preferred_harness=preferred, platforms=platforms, checks=checks)


def register(sub):
    init = sub.add_parser('init', help='Generate a portable Cortex configuration')
    init.add_argument('--data-dir', type=Path)
    init.add_argument('--workspace', type=Path)
    init.add_argument('--platform', choices=PLATFORMS, action='append')
    init.add_argument('--harness', choices=HARNESSES)
    init.add_argument('--dsh-executable')
    init.add_argument('--policy-pack', action='append')
    init.add_argument('--enable-dreaming', action='store_true')
    init.add_argument('--api-url', default=API_URL)
    init.add_argument('--dry-run', action='store_true')
    init.add_argument('--force', action='store_true')
    init.add_argument('--json', action='store_true')
    init.set_defaults(handler=initialize)
    doctor = sub.add_parser('doctor', help='Check configuration, runtime and API health')
    doctor.add_argument('--config', type=Path)
    doctor.add_argument('--api-url')
    doctor.add_argument('--harness', choices=HARNESSES)
    doctor.add_argument('--json', action='store_true')
    doctor.set_defaults(handler=diagnose)

    from .voice.cli import register as register_voice
    register_voice(sub)
