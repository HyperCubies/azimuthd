"""Azimuthctl configuration commands backed by the Core route editor."""
import json
from pathlib import Path
import sqlite3
import shutil

from .model_roles import resolve_effective_model, resolve_spec, normalize_spec
from .platform_registry import activate
from .onboarding import _read, config_path, runtime_paths
from .routes import RouteTable, canonical_document, edit_routes, validate_routes_payload


def settings(args):
    path = config_path(args.config)
    root = _read(path)
    data, routes, _ = runtime_paths(path, root)
    return path, {**root, 'data_dir': str(data), 'state_dir': str(data)}, routes


def target(value):
    p, _, id = value.partition(':')
    if not id or p not in ('slack', 'qq'):
        raise ValueError('expected slack:<channel> or qq:<group>')
    return p, id


def _entry(table, platform, id):
    if platform == 'qq':
        return table.qq_groups(enabled_only=False).get(id)
    return table.slack_channel(id, enabled_only=False)


def cli_spec(value):
    return normalize_spec(json.loads(value) if value.lstrip().startswith('{') else value)


def _availability(spec, root):
    from . import paths
    name = spec['harness']
    if name == 'mock':
        return 'local'
    loader = getattr(paths, f'resolve_{name}_executable', None)
    if not loader:
        return 'unverified'
    exe = spec.get('executable') or loader(root)
    if exe and shutil.which(exe):
        if name == 'codex' and spec['model'] != 'default':
            home = Path((root.get('codex_home') or Path.home()/'.codex'))
            cache = home/'models_cache.json'
            if cache.is_file() and not spec.get('provider'):
                try:
                    entries = json.loads(cache.read_text()).get('models', [])
                    if any(row.get('slug', row.get('model')) == spec['model'] for row in entries):
                        return 'listed in local model cache'
                    return 'not listed in local model cache'
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
        return 'executable found; model access unverified'
    return 'executable unavailable'


def _status(data, root):
    roles = data['model_roles']
    result = []
    for role in sorted(roles):
        spec, _ = resolve_spec('role:' + role, roles)
        result.append({'role': role, 'declared': roles[role], 'effective': spec,
                       'source': 'model_roles:' + role, 'availability': _availability(spec, root),
                       'fallback_availability': [_availability(candidate, root) for candidate in spec.get('fallbacks', [])]})
    return result


def _explain(table, platform, id):
    entry = _entry(table, platform, id)
    if entry is None and not (table.defaults.get(platform) or {}).get('workspace'):
        raise ValueError('route not found')
    entry = entry or {}
    archived = bool(entry.get('archive_only'))
    model, source, role = table.model(platform, id) if not archived else (None, 'archive-only', None)
    return {'target': f'{platform}:{id}', 'enabled': entry.get('enabled', True),
            **{k: entry[k] for k in ('name','access','preset','workspace','session_mode','qq_thread_mode') if k in entry},
            **{k: entry[k] for k in ('preferred_agy_account',) if k in entry},
            'layers': {'route':entry.get('model'), 'platform':(table.defaults.get(platform) or {}).get('model'),
                       'global': table.data['model_roles']['default']},
            'effective': model, 'source': source, 'role': role}


def run(args):
    path, root, filename = settings(args)
    if args.command == 'route' and args.action == 'migrate-legacy':
        return migrate_command(args, path, root, filename)
    table = RouteTable(filename, root=root)
    if args.command == 'models':
        if args.action == 'set-role':
            def update(raw):
                doc = canonical_document(raw, root=root)
                doc['model_roles'][args.role] = cli_spec(args.spec)
                return doc
            edit_routes(filename, root, update)
        result = _status(table.data, root)
        if args.action == 'list':
            if args.live:
                import asyncio
                from .contracts import Session, Target
                from .model_selection import catalogs
                workspace = str(Path(root['data_dir']))
                roles = {r['effective']['harness']: r['effective'] for r in result}
                session = Session('models:list', Target('cli', 'local'), workspace, 'codex', None,
                                  {**root, 'harnesses': {**root.get('harnesses', {}), **roles}})
                models, notes = asyncio.run(catalogs(session))
                return {'models': models, 'notes': notes}
            specs = [r['effective'] for r in result]
            for platform, table_key in (('slack', 'channels'), ('qq', 'groups')):
                for cid, entry in table.data.get(platform, {}).get(table_key, {}).items():
                    if not entry.get('archive_only'):
                        specs.append(table.model(platform, cid)[0])
            unique = {(s['harness'], s['model'], s.get('provider'), s.get('effort')):s for s in specs}
            return {'models': list(unique.values())}
        return {'roles': result}
    if args.command == 'route':
        if args.action == 'list':
            return {'routes': [_explain(table, p, k) for p, entries in (
                ('slack', table.slack_channels(enabled_only=False)), ('qq', table.qq_groups(enabled_only=False)))
                               for k in sorted(entries)]}
        platform, id = target(args.target)
        if args.action == 'set-model':
            table.set_model(platform, id, None if args.spec == 'reset' else cli_spec(args.spec))
        return _explain(table, platform, id)
    if args.action == 'groups':
        rows = activate('qq').discover_routes(root)
        bound = table.qq_groups(enabled_only=False)
        return {'groups': [{'group_id': gid, 'name': item.get('group_name'),
                            'bound': gid in bound, 'enabled': bool(bound.get(gid, {}).get('enabled', True)) if gid in bound else False}
                           for gid, item in sorted(rows.items())]}
    return add_group(args, root, filename)


def add_group(args, root, filename):
    candidate = activate('qq').configure_route
    if candidate is None:
        raise ValueError('QQ platform adapter unavailable')
    def update(raw):
        return candidate(raw, root, args.group, action=args.action, access=args.access,
                         mode=args.mode, preset=getattr(args, 'preset', None),
                         workspace=getattr(args, 'workspace', None), model=cli_spec(args.model) if args.model else None,
                         senders=getattr(args, 'authorized_sender', None), name=getattr(args, 'name', None))[0]
    edit_routes(filename, root, update)
    return _explain(RouteTable(filename, root=root), 'qq', args.group)


def migrate_command(args, cfg_path, root, filename):
    from .atomic_config import write_json
    from .route_migration import markdown, migrate, slack_config
    inputs = [cfg_path, filename]
    raw = _read(filename)
    db = root.get('db_path') or root.get('db')
    if db:
        inputs.append(Path(cfg_path.parent)/db)
    slack, directory = slack_config(root, cfg_path.parent)
    provider = root.get('providers', {}).get('slack') or {}
    if provider.get('config_file') or provider.get('legacy_config'):
        inputs.append(cfg_path.parent/(provider.get('config_file') or provider['legacy_config']))
    inputs.append(directory/'thread-model-policy.json')
    if slack.get('workspace_routes_file'):
        workspaces_file = cfg_path.parent / slack['workspace_routes_file']
        inputs.append(workspaces_file)
        if workspaces_file.is_file():
            inputs.extend(Path(entry['workspace'])/'.slack-harness.json'
                          for entry in _read(workspaces_file).get('channels', {}).values() if entry.get('workspace'))
    if slack.get('workspace'):
        inputs.append(Path(slack['workspace'])/'.slack-harness.json')
    for key, basename in (('session_policies_file', 'session-policies.json'), ('reply_modes_file','reply-modes-v2.json')):
        inputs.append(Path(slack[key]) if slack.get(key) else directory/basename)
    for name, key in (('slack', 'channels'), ('qq', 'groups')):
        for entry in (raw.get('platforms', {}).get(name) or raw.get(name, {})).get(key, {}).values():
            if name == 'slack' and entry.get('workspace'):
                inputs.append(Path(entry['workspace'])/'.slack-harness.json')
            for field in ('configuration_source', 'legacy_config_path'):
                if entry.get(field):
                    inputs.append(cfg_path.parent/entry[field])
    outputs = [args.output, args.audit_report] + ([args.markdown] if args.markdown else [])
    if len({o.resolve() for o in outputs}) != len(outputs):
        raise ValueError('migration outputs must be distinct')
    for output in outputs:
        if output.is_symlink() or any(p.resolve() == output.resolve()
                or (p.is_file() and output.is_file() and p.samefile(output)) for p in inputs):
            raise ValueError('migration output must not replace an input')
        if output.name in {'.slack-harness.json','thread-model-policy.json','core.sqlite3'}:
            raise ValueError('use a distinct candidate or report filename')
    from .config_guard import check_file, require_service_user
    for output in outputs:
        uid = require_service_user(output.parent)
        if output.exists():
            check_file(output, uid)
    if args.apply:
        captured = {}
        def update(current):
            candidate, rows = migrate(current, root, cfg_path.parent)
            captured.update(rows=rows)
            return candidate
        candidate = edit_routes(filename, root, update)
        rows = captured['rows']
    else:
        candidate, rows = migrate(raw, root, cfg_path.parent)
    write_json(args.output, candidate, mode=0o600)
    write_json(args.audit_report, {'applied': args.apply, 'routes': rows}, mode=0o600)
    if args.markdown:
        from .config_guard import require_service_user
        import os
        import tempfile
        require_service_user(args.markdown.parent)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=args.markdown.parent, delete=False) as file:
            file.write(markdown(rows))
        os.replace(file.name, args.markdown)
    return {'applied':args.apply, 'candidate':str(args.output), 'audit_report':str(args.audit_report),
            'slack':sum(r['platform']=='slack' for r in rows), 'qq':sum(r['platform']=='qq' for r in rows),
            'model_differences':sum(r['model_changed'] for r in rows)}


def doctor(root, data, path):
    from .route_migration import core_choices, slack_config
    warnings = []
    try:
        slack, directory = slack_config(root, path.parent)
        workspaces = {slack.get('workspace'), (data.get('defaults', {}).get('slack') or {}).get('workspace')}
        workspaces |= {entry.get('workspace') for entry in data.get('slack', {}).get('channels', {}).values()}
        retired = [directory/'thread-model-policy.json'] if slack else []
        retired.extend(Path(w)/'.slack-harness.json' for w in workspaces if w)
        if any(f.is_file() for f in retired) or slack.get('channel_models'):
            warnings.append('retired Slack model sources present; run azimuthctl route migrate-legacy')
        db = root.get('db_path') or root.get('db')
        if db and any(choice is not None for choice in core_choices(path.parent/db).values()):
            warnings.append('retired model_defaults rows present; run azimuthctl route migrate-legacy')
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        warnings.append(f'legacy inputs could not be inspected ({type(exc).__name__})')
    for role in _status(data, root):
        if role['availability'] in ('executable unavailable', 'not listed in local model cache', 'unverified'):
            warnings.append(f"{role['role']}: {role['availability']}; run azimuthctl models status")
    return warnings


def register(sub):
    groups = {name: sub.add_parser(name, help=description) for name, description in (
        ('models', 'Inspect or edit configured model roles'), ('route', 'Inspect, edit or migrate platform routes'),
        ('qq', 'Discover or configure QQ groups'))}
    def action(group, name, help):
        children = commands.setdefault(group, groups[group].add_subparsers(dest='action', required=True)) if group not in commands else commands[group]
        parser = children.add_parser(name, help=help)
        parser.add_argument('--config', type=Path)
        parser.set_defaults(handler=run, json=True)
        return parser

    commands = {}
    action('models', 'status', 'Show effective roles and local availability evidence')
    action('models', 'list', 'List declared models, or query live catalogs').add_argument('--live', action='store_true')
    role = action('models', 'set-role', 'Change a role by name')
    role.add_argument('role')
    role.add_argument('spec')
    action('route', 'list', 'List Slack and QQ routes')
    action('route', 'show', 'Show declaration layers and effective model').add_argument('target')
    model = action('route', 'set-model', 'Set a model spec or reset to inheritance')
    model.add_argument('target')
    model.add_argument('spec')
    migrate = action('route', 'migrate-legacy', 'Make a read-only migration candidate and comparison')
    migrate.add_argument('--output', required=True, type=Path)
    migrate.add_argument('--audit-report', required=True, type=Path)
    migrate.add_argument('--markdown', type=Path)
    migrate.add_argument('--apply', action='store_true', help='Replace the configured route table in place')
    action('qq', 'groups', 'Show visible groups and binding status')
    add = action('qq', 'add-group', 'Add a new group to routes.json')
    add.add_argument('group')
    add.add_argument('--access', required=True, choices=('private','semi_public','public'))
    add.add_argument('--preset', choices=('az_like',))
    add.add_argument('--workspace')
    add.add_argument('--mode', choices=('coordinator','routed','per_request','direct'))
    add.add_argument('--model')
    add.add_argument('--authorized-sender', action='append')
    add.add_argument('--name', help='Friendly name shown in the route list')
    mode = action('qq', 'set-mode', 'Change an existing QQ group mode')
    mode.add_argument('group')
    mode.add_argument('--access', choices=('private','semi_public','public'))
    mode.add_argument('--mode', required=True, choices=('coordinator','routed','per_request','direct'))
    mode.add_argument('--model')
