"""Project registry state into the host launch paths and service-ingress."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, NamedTemporaryFile
from time import perf_counter

from .client import Parser, get_result, run
from .host_registry import commands, links, provider, read_policy, scan


def host_links(plugins, task_entry, **options):
    if any('azimuth-task' in command['aliases'] for _, command in commands(plugins)):
        raise ValueError('Reserved task client name: azimuth-task')
    generated = links(plugins, task_entry, **options)
    # Same lease-scoped client as the existing public launcher, not a new grant.
    generated['public']['azimuth-task'] = generated['public']['cortex-task']
    return generated


def write_json(path, obj, *, mode):
    with NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as f:
        stage = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fchmod(f.fileno(), mode)
            f.close()
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def gateway(subcommand, file, registry, source):
    env = {**os.environ, 'PYTHONPATH': str(source), 'SERVICE_INGRESS_REGISTRY_DIR': str(registry)}
    subprocess.run([sys.executable, '-m', 'service_ingress.cli', subcommand, str(file)],
                   env=env, check=True, stdout=subprocess.DEVNULL)


def exchange(source, destination):
    """Linux renameat2 atomically replaces both public/private directory views."""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    at_fdcwd, rename_exchange = -100, 2  # Linux renameat2(2) constants.
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(destination), rename_exchange):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def sync(args, plugins):
    from .workspace_index import cards, publish, workspace_routes

    policy = read_policy(args.policy)
    all_routes = workspace_routes(args.routes)
    only = args.workspace_filter.resolve() if args.workspace_filter else None
    routes = {path: identities for path, identities in all_routes.items()
              if not args.no_workspaces and (only is None or path == only)}
    generated = host_links(plugins, args.task_entry, policy=policy, admin_entry=args.admin_entry,
                           controllers={identity for entries in all_routes.values() for identity in entries})
    workspaces = {path: cards(plugins, identities, policy) for path, identities in routes.items()}
    if getattr(args, 'workspace_cards_only', False):
        selected = {path: files for path, files in workspaces.items() if 'context-controls.md' in files}
        if not args.dry_run:
            for path, files in selected.items():
                publish(path, files, exchange=exchange)
        return {'workspace_cards_only': True, 'dry_run': args.dry_run,
                'workspaces': list(map(str, selected))}
    providers = [provider(p, controller_acl=args.ingress_controller_acl, policy=policy) for p in plugins if p['runtime']['kind'] == 'daemon']
    if len({p['mount'] for p in providers if p['enabled']}) != sum(p['enabled'] for p in providers):
        raise ValueError('Duplicate ingress mount')
    if not args.task_entry.is_file() or not os.access(args.task_entry, os.X_OK):
        raise ValueError('cortex-task entrypoint is not executable')
    if args.dry_run:
        return {'links': generated, 'providers': providers, 'index': str(args.index),
                'workspaces': list(map(str, workspaces))}
    args.bin_root.parent.mkdir(parents=True, exist_ok=True)
    with (args.bin_root.parent / '.plugin-sync.lock').open('a') as lock, TemporaryDirectory(dir=args.bin_root.parent) as raw:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stage = Path(raw)
        upcoming = stage / 'bin'
        upcoming.mkdir(mode=0o755)
        for scope, items in generated.items():
            current = args.bin_root / scope
            if current.is_dir() and any(not entry.is_symlink() for entry in current.iterdir()):
                raise ValueError('Unexpected non-symlink in managed plugin directory')
            ready = upcoming / scope
            ready.mkdir(mode=0o700 if scope != 'public' else 0o755, parents=True)
            for name, target in items.items():
                (ready / name).symlink_to(target)
        for item in providers:
            file = stage / (item['name'] + '.json')
            write_json(file, item, mode=0o600)
            gateway('validate', file, args.ingress_registry, args.ingress_src)
        # Refuse collisions with untouched providers before installing the
        # first file, preserving a valid live registry throughout.
        mounts = {p['mount']: p['name'] for p in providers if p['enabled']}
        for existing in args.ingress_registry.glob('*.json'):
            current = json.loads(existing.read_bytes())
            name, mount = current['name'], current['mount']
            if mount in mounts and mounts[mount] != name:
                raise ValueError('Ingress mount is already used: ' + mount)
        for item in providers:
            current = args.ingress_registry / (item['name'] + '.json')
            if current.is_file() and json.loads(current.read_bytes()) == item:
                continue
            if item['enabled']:
                gateway('enable', stage / current.name, args.ingress_registry, args.ingress_src)
            elif current.exists():
                gateway('disable', item['name'], args.ingress_registry, args.ingress_src)
        if args.bin_root.exists():
            exchange(upcoming, args.bin_root)
        else:
            upcoming.rename(args.bin_root)
        write_json(args.index, {'schema_version': 1, 'plugins': plugins}, mode=0o600)
        for path, files in workspaces.items():
            publish(path, files, exchange=exchange)
    return {'ok': True, 'plugins': len(plugins), 'publications': len(providers), 'index': str(args.index),
            'workspaces': len(workspaces)}


def verify(args, plugins):
    from .workspace_index import workspace_routes

    routes = workspace_routes(args.routes)
    generated = host_links(plugins, args.task_entry, policy=read_policy(args.policy), admin_entry=args.admin_entry,
                           controllers={identity for entries in routes.values() for identity in entries})
    checks = []
    primary = {cmd["bin"] for _, cmd in commands(plugins)} | {"cortex-task", "cortex-plugin"}
    for scope, items in generated.items():
        location = args.bin_root / scope
        for name, target in items.items():
            path = location / name
            valid = path.is_symlink() and path.resolve() == Path(target).resolve() and path.exists()
            if not valid:
                checks.append({'command': name, 'ok': False, 'detail': 'Missing or incorrect link'})
                continue
            begin = perf_counter()
            proc = subprocess.run([str(path), '--help'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            ms = (perf_counter() - begin) * 1000
            checks.append({'command': name, 'ok': proc.returncode == 0 and (name not in primary or ms < 50),
                           'help_ms': round(ms, 2), 'returncode': proc.returncode})
    isolated = not (set(generated['public']) & set(generated['private']))
    isolated &= (args.bin_root / 'private').is_dir() and (args.bin_root / 'private').stat().st_mode & 0o777 == 0o700
    isolated &= (args.bin_root / 'public').is_dir() and {p.name for p in (args.bin_root / 'public').iterdir()} == generated['public'].keys()
    health = get_result('/_ingress/health')
    return {'ok': isolated and health.get('status') == 'ok' and all(c['ok'] for c in checks),
            'links_isolated': isolated, 'ingress': health, 'checks': checks}


def cli(*, tools, state, ingress_registry, ingress_src, admin_entry):
    def main():
        p = Parser(description='List, inspect, sync, or verify Cortex plugins.')
        p.add_argument('--tools-root', type=Path, default=tools)
        p.add_argument('--bin-root', type=Path, default=state / 'plugins-bin')
        p.add_argument('--index', type=Path, default=state / 'plugins-index.json')
        p.add_argument('--ingress-registry', type=Path, default=ingress_registry)
        from cortex.paths import resolve_task_executable
        source = state / 'runtime-checkout/bin/cortex-task'
        p.add_argument('--task-entry', type=Path, default=resolve_task_executable(source) or source)
        p.add_argument('--policy', type=Path, default=state / 'plugin-policy.json')
        sub = p.add_subparsers(dest='command', required=True)
        l = sub.add_parser('list', help='List registered command summaries')
        l.add_argument('--access', choices=['public', 'semi_public', 'private', 'scoped', 'all'], default='all')
        l.add_argument('--json', action='store_true')
        i = sub.add_parser('info', help='Read plugin metadata')
        i.add_argument('name')
        s = sub.add_parser('sync', help='Compile manifest projections')
        s.add_argument('--dry-run', action='store_true')
        s.add_argument('--workspace-cards-only', action='store_true',
                       help='Refresh private Slack workspace Markdown cards without changing launchers or gateway')
        s.add_argument('--ingress-controller-acl', action='store_true',
                       help='emit extended gateway manifests only after ingress is upgraded')
        v = sub.add_parser('verify', help='Verify launcher paths, help latency and gateway health')
        v.add_argument('--json', action='store_true')
        for subcommand in (s, v):
            subcommand.add_argument('--routes', type=Path, default=state / 'routes.json')
            subcommand.add_argument('--no-workspaces', action='store_true')
            subcommand.add_argument('--workspace-filter', type=Path)
        args = p.parse_args()
        args.admin_entry, args.ingress_src = admin_entry, ingress_src
        plugins = scan(args.tools_root)
        if args.command == 'sync':
            try:
                return sync(args, plugins)
            except subprocess.CalledProcessError as exc:
                raise ValueError('service-ingress rejected the projection') from exc
        if args.command == 'verify':
            result = verify(args, plugins)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if not result['ok']:
                raise SystemExit(1)
            return None
        if args.command == 'info':
            for entry in plugins:
                if args.name == entry['name'] or any(args.name in [cmd['bin'], *cmd['aliases']] for cmd in entry['commands']):
                    return entry
            raise ValueError('Unknown plugin')
        rows = [{k: c[k] for k in ('bin', 'summary')} | {'access': entry['access'], 'name': entry['name']}
                for entry, c in commands(plugins, access=None if args.access == 'all' else args.access)]
        if args.json:
            return rows
        for row in rows:
            print(f"{row['bin']} [{row['access']}] — {row['summary']}")
    return run(main)
