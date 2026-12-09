"""Unified declarative route table with fail-safe mtime_ns hot reload."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import json
from pathlib import Path
from typing import Any

from .contracts import Session, Target, CortexError
from .model_roles import DEFAULT_ROLES, normalize_spec, resolve_spec, resolve_effective_model


def _empty_table() -> dict[str, Any]:
    return {
        'schema_version': 1,
        'defaults': {},
        'slack': {'channels': {}, 'default_workspace': None},
        'qq': {'groups': {}},
    }


VALID_SCHEMA_VERSIONS = {1, 2, 3, 'v1', 'v2', '2026-11-03-cortex-routes-v1'}


def sync_preferred_agy_account(cfg, route):
    """Apply the current route policy, including removal of a stale override."""
    cfg.pop('preferred_agy_account', None)
    if route.get('preferred_agy_account') is not None:
        cfg['preferred_agy_account'] = route['preferred_agy_account']


def validate_routes_payload(raw: Any, *, root=None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('routes.json requires a JSON object')
    sv = raw.get('schema_version', 1)
    if not isinstance(sv, (int, str)) or type(sv) is bool or sv not in VALID_SCHEMA_VERSIONS:
        raise ValueError(f'routes.json unsupported schema_version={sv!r}')
    root = root or {}
    raw = deepcopy(raw)
    roles = raw.get('model_roles', DEFAULT_ROLES)
    if not isinstance(roles, dict) or 'default' not in roles:
        raise ValueError('model_roles must define default')
    roles = {name: normalize_spec(spec) for name, spec in roles.items()}
    for name in roles:
        if not isinstance(name, str):
            raise ValueError('model role names must be strings')
        normalize_spec('role:' + name)
        resolve_spec('role:' + name, roles)

    def normalize_models(entry, harness='codex'):
        if not isinstance(entry, dict):
            raise ValueError('route/default must be an object')
        if entry.get('model') is not None:
            value = normalize_spec(entry['model'], legacy=sv != 3, harness=harness, effort=entry.get('effort'))
            resolve_spec(value, roles)
            entry['model'] = value
        if sv == 3 and 'effort' in entry:
            raise ValueError('effort belongs in the model object')

    from .platform_registry import activate
    declarations = raw.get('platforms', {})
    if not isinstance(declarations, dict):
        raise ValueError('platforms must be an object')
    platforms = {}
    for name in ('slack', 'qq'):
        if name in raw and name not in declarations:
            declarations = {**declarations, name:raw[name] or {}}
    for name, spec in declarations.items():
        adapter = activate(name)
        if adapter is None or not isinstance(spec, dict):
            raise ValueError(f'invalid or unregistered platform: {name}')
        if name in raw and name in ('slack', 'qq') and spec != raw[name]:
            raise ValueError(f'conflicting declarations for platform {name}')
        spec = adapter.validate_routes(spec) if adapter.validate_routes else dict(spec)
        if name not in ('slack', 'qq'):
            routes = spec.get('routes', {})
            if not isinstance(routes, dict) or any(not isinstance(v, dict) or not v.get('workspace') for v in routes.values()):
                raise ValueError(f'{name}.routes requires workspace entries')
        platforms[name] = spec
    defaults = raw.get('defaults') or {}
    slack = platforms.get('slack', raw.get('slack')) or {}
    qq = platforms.get('qq', raw.get('qq')) or {}
    if not isinstance(defaults, dict) or not isinstance(slack, dict) or not isinstance(qq, dict):
        raise ValueError('routes.json defaults/slack/qq must be objects')
    exclusions = slack.get('context_rebuild_excluded_channels', [])
    if not isinstance(exclusions, list) or not all(isinstance(channel, str) and channel for channel in exclusions):
        raise ValueError('slack.context_rebuild_excluded_channels must be a list of channel IDs')
    channels = slack.get('channels') or {}
    groups = qq.get('groups') or {}
    if not isinstance(channels, dict) or not isinstance(groups, dict):
        raise ValueError('routes.json slack.channels and qq.groups must be objects')
    for platform in platforms.keys() | {'slack', 'qq'}:
        if platform in defaults:
            normalize_models(defaults[platform])
    if isinstance(slack.get('default_workspace'), dict):
        normalize_models(slack['default_workspace'])
    for platform, declaration in platforms.items():
        for entry in (declaration.get('routes') or {}).values():
            normalize_models(entry)
    default_slack_home = (defaults.get('slack') or {}).get('codex_home') if isinstance(defaults.get('slack'), dict) else None
    norm_channels: dict[str, dict[str, Any]] = {}
    for cid, entry in channels.items():
        if not isinstance(entry, dict) or not entry.get('workspace'):
            raise ValueError(f'slack channel {cid} missing workspace')
        _validate_generation(entry)
        _validate_agy_preference(entry)
        ch = dict(entry)
        normalize_models(ch)
        if not ch.get('codex_home') and default_slack_home:
            ch['codex_home'] = default_slack_home
        norm_channels[str(cid)] = ch
    norm_groups: dict[str, dict[str, Any]] = {}
    for gid, entry in groups.items():
        if not isinstance(entry, dict):
            raise ValueError(f'qq group {gid} must be an object')
        if str(entry.get('group_id') or gid) != str(gid):
            raise ValueError(f'qq group {gid} mismatched group_id')
        _validate_agy_preference(entry)
        if entry.get('archive_only') is True:
            account = str(entry.get('archive_expected_self_id') or '')
            if not account.isdecimal() or int(account) <= 0:
                raise ValueError(f'qq archive group {gid} requires archive_expected_self_id')
            norm_groups[str(gid)] = {**entry, 'group_id': str(gid), 'enabled': False}
            continue
        adapter = activate('qq')
        if not adapter or not adapter.normalize_route:
            raise ValueError('QQ platform adapter unavailable')
        entry = adapter.normalize_route(str(gid), entry, defaults, root, strict=sv == 3)
        normalize_models(entry, entry.get('agent') or 'codex')
        _validate_generation(entry)
        if entry.get('workspace_generation') and (entry['scope'] != 'private' or entry['session_mode'] != 'persistent'):
            raise ValueError('QQ workspace_generation requires a private persistent route')
        norm_groups[str(gid)] = entry
    if sv == 3:
        _check_public_roots(norm_groups, norm_channels, defaults, slack, root)
        for gid, group in norm_groups.items():
            if not group.get('archive_only'):
                group['_model_spec'] = resolve_effective_model(
                    {'qq': {'groups': norm_groups}, 'defaults': defaults, 'model_roles': roles}, 'qq', gid)[0]
    slack = {**slack, 'channels': norm_channels}
    qq = {**qq, 'groups': norm_groups}
    platforms.update(slack=slack, qq=qq)
    return {
        **raw,
        'platforms': platforms,
        'schema_version': sv,
        'model_roles': roles,
        'defaults': defaults,
        'slack': slack,
        'qq': qq,
    }


def _validate_agy_preference(entry):
    from cortex_harness.agy_accounts import valid_account_id
    if 'preferred_agy_account' in entry and not valid_account_id(entry['preferred_agy_account']):
        raise ValueError('preferred_agy_account must be a non-empty AGY account ID')


def _check_public_roots(groups, channels, defaults, slack, root):
    from cortex_harness.agy_accounts import public_accounts_root

    def roots(entry):
        return [Path(entry[key]).resolve() for key in ('workspace', 'project_dir', 'codex_home', 'agy_home') if entry.get(key)]

    shared = {Path(value) for entry in groups.values() for value in entry.get('_shared_views', {}).values()}
    for entry in (*groups.values(), *channels.values(), slack.get('default_workspace') or {}):
        for path in roots(entry):
            if any(path.is_relative_to(view) or view.is_relative_to(path) for view in shared):
                raise ValueError('QQ shared resource overlaps a route workspace or native home')
    for entry in groups.values():
        for key in ('db_path', 'archive_source', 'media_root'):
            if not entry.get(key):
                continue
            state = Path(entry[key]).resolve()
            if any(state.is_relative_to(view) for view in shared):
                raise ValueError('QQ shared resource contains group state')
            if entry.get('access') == 'public' and state.is_relative_to(Path(entry['workspace']).resolve()):
                raise ValueError('QQ public group state cannot be stored in its execution workspace')

    reserved = [Path.home().joinpath(name).resolve() for name in ('.codex','.config','.ssh')]
    reserved.extend(Path(name).resolve() for name in ('/etc','/proc','/sys','/dev','/boot','/usr','/root'))
    reserved.extend(Path(path).resolve() for path in root.get('qq_private_roots', []))
    for entry in (*channels.values(), slack.get('default_workspace') or {},
                  defaults, defaults.get('slack') or {}, defaults.get('qq') or {},
                  *(entry for entry in groups.values() if entry.get('access') != 'public')):
        reserved.extend(roots(entry))
    for gid, entry in groups.items():
        if entry.get('access') != 'public':
            continue
        native_roots = roots(entry)
        if entry.get('preferred_agy_account') not in (None, 'primary'):
            mirrors = public_accounts_root(entry['agy_home'])
            if mirrors.resolve() != mirrors or any(
                    mirrors.is_relative_to(view) or view.is_relative_to(mirrors) for view in shared):
                raise ValueError(f'QQ public group {gid} AGY account mirror overlaps shared resources or uses a symlink')
            native_roots.append(mirrors)
        for path in native_roots:
            if path == Path('/') or any(path.is_relative_to(p) or p.is_relative_to(path) for p in reserved):
                raise ValueError(f'QQ public group {gid} path overlaps another public or private root: {path}')
            for key in ('data_dir', 'state_dir'):
                if root.get(key) and Path(root[key]).resolve().is_relative_to(path):
                    raise ValueError(f'QQ public group {gid} path covers the {key}')
            reserved.append(path)


def canonical_document(raw, *, root=None):
    """Convert declaration shape without persisting inferred workspaces or aliases."""
    normalized = validate_routes_payload(raw, root=root)
    version = normalized['schema_version']
    result = {k: deepcopy(v) for k, v in raw.items() if k not in ('slack', 'qq', 'platforms', 'defaults', 'model_roles')}
    result.update(schema_version=3, model_roles=normalized['model_roles'], defaults=normalized['defaults'])
    result['platforms'] = deepcopy(raw.get('platforms', {}))
    for name in ('slack', 'qq'):
        if name in raw:
            result['platforms'].setdefault(name, deepcopy(raw[name]))
        table_key = 'channels' if name == 'slack' else 'groups'
        for ident, entry in result['platforms'].get(name, {}).get(table_key, {}).items():
            norm = normalized[name][table_key][ident]
            if norm.get('model') is not None:
                entry['model'] = norm['model']
            entry.pop('effort', None)
            if name == 'qq' and not entry.get('archive_only'):
                entry['access'] = norm['access']
                entry.pop('scope', None)
                entry.pop('configuration_source', None)
                if entry.get('legacy_config_path') and not entry.get('configuration'):
                    raise ValueError('import external QQ configuration with route migrate-legacy first')
                entry.pop('legacy_config_path', None)
                nested = ((entry.get('configuration') or {}).get('bindings') or {}).get(ident, {})
                nested.pop('access', None)
        default = result['platforms'].get(name, {}).get('default_workspace')
        if isinstance(default, dict):
            default.update(normalized[name]['default_workspace'])
            default.pop('effort', None)
    if version != 3:
        for default in result['defaults'].values():
            if isinstance(default, dict):
                default.pop('effort', None)
    return result


@contextmanager
def route_edit(path, root):
    """Stage a validated edit under the same lock as every other writer.

    Ordered IM controls can stage their durable receipt before committing the
    file; presentation errors then leave both the old routes and receipt intact.
    """
    from .atomic_config import write_json
    from .config_guard import check_file, config_lock, require_service_user

    path = Path(path)
    with config_lock(path):
        if path.exists() or path.is_symlink():
            check_file(path, require_service_user(path.parent))
            before = json.loads(path.read_text(encoding='utf-8'))
        else:
            before = {}
        after = before
        def stage(update):
            nonlocal after
            candidate = update(deepcopy(after))
            if not isinstance(candidate, dict) or candidate.get('schema_version') != 3:
                raise ValueError('route edits must write schema_version 3')
            checked = validate_routes_payload(candidate, root=root)
            after = candidate
            return checked
        yield stage
        if after != before:
            write_json(path, after)


def edit_routes(path, root, update):
    result = None
    def save(raw):
        nonlocal result
        result = update(raw)
        return result
    with route_edit(path, root) as stage:
        stage(save)
    return result


def set_route_model(raw, platform, channel, spec, *, root=None, workspace=None):
    if platform not in ('slack', 'qq'):
        raise ValueError('expected slack:<channel> or qq:<group>')
    document = canonical_document(raw, root=root)
    section = document['platforms'].setdefault(platform, {})
    entries = section.setdefault('channels' if platform == 'slack' else 'groups', {})
    if channel not in entries:
        if platform != 'slack':
            raise ValueError('unknown QQ group; use qq add-group first')
        inherited = workspace or section.get('default_workspace') or document['defaults'].get('slack') or {}
        profile = {k: inherited[k] for k in ('workspace', 'codex_home', 'name') if inherited.get(k)}
        if not profile.get('workspace'):
            raise ValueError('unknown Slack channel and no workspace declared')
        entries[channel] = profile
    entry = entries[channel]
    if entry.get('archive_only'):
        raise ValueError('archive-only QQ group cannot run a model')
    if spec is None:
        entry.pop('model', None)
    else:
        entry['model'] = normalize_spec(spec)
    return document


def generation_key(key: str, route: dict | None) -> str:
    generation = (route or {}).get('workspace_generation')
    return f'{key}:g:{generation}' if generation else key


def _validate_generation(entry):
    if 'workspace_generation' in entry:
        generation = entry['workspace_generation']
        if type(generation) is not int or generation <= 0:
            raise ValueError('workspace_generation must be a positive Unix second')
        if not entry.get('codex_home'):
            raise ValueError('workspace_generation requires an explicit codex_home')


class RouteTable:
    """Hot-reloadable route table backed by routes.json on disk.

    If a subsequent reload encounters malformed JSON or schema errors, the last
    validated table stays active and an incident is recorded if a Store is bound.
    """

    def __init__(self, path: str | Path, *, store=None, root=None):
        self.path = Path(path)
        self.store = store
        self.root = root or {}
        if store is not None:
            store.event_route_table = self
        self._mtime_ns: int | None = None
        self._data: dict[str, Any] = _empty_table()
        self.last_error: str | None = None
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> bool:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            if self._mtime_ns is None:
                self._data = _empty_table()
            return False
        if not force and self._mtime_ns == stat.st_mtime_ns:
            return False
        try:
            parsed = validate_routes_payload(json.loads(self.path.read_text(encoding='utf-8')), root=self.root)
        except Exception as exc:
            self.last_error = str(exc)
            if self.store is not None:
                self.store.incident('routes-reload', {'code': 'routes_invalid', 'path': str(self.path), 'detail': str(exc)})
            if self._mtime_ns is None:
                raise
            return False
        self._data = parsed
        self._mtime_ns = stat.st_mtime_ns
        self.last_error = None
        if self.store is not None:
            self.store.resolved('routes-reload', {'functional_check': 'routes_valid', 'mtime_ns': self._mtime_ns})
        return True

    def reload_if_changed(self) -> bool:
        return self.reload(force=False)

    @property
    def data(self) -> dict[str, Any]:
        self.reload()
        return self._data

    @property
    def mtime_ns(self) -> int | None:
        self.reload()
        return self._mtime_ns

    @property
    def defaults(self) -> dict[str, Any]:
        return dict(self.data.get('defaults') or {})

    def route(self, platform: str, channel: str) -> dict | None:
        if platform == 'slack':
            return self.slack_channel(channel)
        if platform == 'qq':
            return self.qq_group(channel)
        entry = self.data.get('platforms', {}).get(platform, {}).get('routes', {}).get(str(channel))
        return dict(entry) if entry and entry.get('enabled', True) else None

    def model(self, platform, channel, **options):
        return resolve_effective_model(self.data, platform, channel, **options)

    def set_model(self, platform, channel, spec, *, workspace=None, stage=None):
        def update(raw):
            return set_route_model(raw, platform, channel, spec, root=self.root, workspace=workspace)
        if stage is not None:
            return resolve_effective_model(stage(update), platform, channel)
        edit_routes(self.path, self.root, update)
        self.reload(force=True)
        return self.model(platform, channel)

    def session_policy(self, platform, channel):
        """Resolved context and presentation settings; explicit false/[] are meaningful."""
        defaults = self.defaults
        sources = (self.route(platform, channel) or {}, defaults.get(platform) or {}, defaults)
        keys = ('policy_packs', 'context_profile', 'turn_diff', 'announce_tool_reuse')
        if platform == 'slack':
            keys += ('public', 'semi_public', 'allow_member_calibration', 'dreaming_point_reads')
        result = {}
        for source in reversed(sources):
            if isinstance(source, dict):
                result.update({key: source[key] for key in keys if key in source})
        # Account selection belongs to the destination route, not a model
        # choice, inherited workspace default or source conversation.
        if platform in ('qq', 'slack'):
            section = 'groups' if platform == 'qq' else 'channels'
            explicit_route = self.data[platform].get(section, {}).get(str(channel), {})
            if sources[0] and 'preferred_agy_account' in explicit_route:
                result['preferred_agy_account'] = explicit_route['preferred_agy_account']
        for flag in ('public', 'semi_public', 'announce_tool_reuse', 'allow_member_calibration', 'dreaming_point_reads'):
            if flag in result and type(result[flag]) is not bool:
                raise ValueError(f'{flag} must be boolean')
        return result

    def slack_context_policy(self, channel):
        """Read current route vetoes even for durable sessions in a disabled channel."""
        data = self.data
        slack = data.get('slack') or {}
        entry = (slack.get('channels') or {}).get(str(channel), slack.get('default_workspace')) or {}
        defaults = data.get('defaults') or {}
        fields = ('context_profile', 'public', 'semi_public', 'observation', 'ephemeral')
        settings, policy = {}, {}
        for source in (defaults, defaults.get('slack') or {}, entry):
            options = source.get('context_rebuild')
            if isinstance(options, dict):
                settings.update(options)
            policy.update({key: source[key] for key in fields if key in source})
        return {**policy, 'settings': settings, 'disabled': not entry.get('enabled', True),
                'excluded': str(channel) in slack.get('context_rebuild_excluded_channels', [])}

    def slack_config(self) -> dict[str, Any]:
        return dict(self.data.get('slack') or {})

    def slack_channels(self, *, enabled_only: bool = True) -> dict[str, dict[str, Any]]:
        return {
            str(k): dict(v)
            for k, v in (self.data.get('slack', {}).get('channels') or {}).items()
            if (not enabled_only or v.get('enabled', True))
        }

    def slack_channel(self, channel_id: str, *, enabled_only: bool = True) -> dict[str, Any] | None:
        channels = self.data.get('slack', {}).get('channels') or {}
        entry = channels.get(str(channel_id))
        if entry is not None:
            return dict(entry) if not enabled_only or entry.get('enabled', True) else None
        default = self.data.get('slack', {}).get('default_workspace')
        return dict(default) if isinstance(default, dict) else None

    def qq_groups(self, scope: str | None = None, *, enabled_only: bool = True) -> dict[str, dict[str, Any]]:
        groups = self.data.get('qq', {}).get('groups') or {}
        result: dict[str, dict[str, Any]] = {}
        for gid, entry in groups.items():
            if enabled_only and not entry.get('enabled', True):
                continue
            if scope is not None and entry.get('scope') != scope:
                continue
            result[str(gid)] = dict(entry)
        return result

    def qq_group(self, group_id: str) -> dict[str, Any] | None:
        entry = (self.data.get('qq', {}).get('groups') or {}).get(str(group_id))
        if not entry or not entry.get('enabled', True):
            return None
        return dict(entry)

    def qq_archive_only(self, group_id: str) -> bool:
        entry = (self.data.get('qq', {}).get('groups') or {}).get(str(group_id)) or {}
        return entry.get('archive_only') is True

    def activity_groups(self) -> dict[str, dict[str, Any]]:
        return {
            gid: entry
            for gid, entry in self.qq_groups().items()
            if isinstance(entry.get('activity'), dict) and entry['activity'].get('enabled')
        }

    def summary(self) -> dict[str, Any]:
        data = self.data
        groups = data.get('qq', {}).get('groups') or {}
        return {
            'path': str(self.path),
            'mtime_ns': self._mtime_ns,
            'last_error': self.last_error,
            'slack_channels': len([k for k, v in (data.get('slack', {}).get('channels') or {}).items() if v.get('enabled', True)]),
            'qq_private_groups': len([k for k, v in groups.items() if v.get('enabled', True) and v.get('scope') == 'private']),
            'qq_public_groups': len([k for k, v in groups.items() if v.get('enabled', True) and v.get('scope') == 'public']),
            'activity_groups': sorted(self.activity_groups().keys()),
        }


class RouteBindings:
    """Compose platform-owned identity sources without importing their code."""
    def __init__(self,core,route_table,*,sources=None):
        self.core,self.routes,self.sources=core,route_table,sources or {}
    def resolve(self,target):
        source=self.sources.get(target.platform)
        return source.resolve(target) if source else None
    def template(self,target):
        source=self.sources.get(target.platform)
        factory=getattr(source,'template',None)
        return factory(target) if factory else self.resolve(target)
    def spawn_session(self,base,target,model=None):
        source=self.sources.get(target.platform)
        factory=getattr(source,'spawn_session',None)
        if factory:return factory(base,target,model)
        from .sessions import derive_session
        return derive_session(self.core,base,target,model,reuse_target=True)
    def spawn_lead_session(self,base,target,model=None):
        return self.sources[target.platform].spawn_lead_session(base,target,model)
    def catalog(self,query=''):
        rows=[];seen=set()
        for source in self.sources.values():
            for item in source.catalog(query):
                key=json.dumps(item['target'],sort_keys=True)
                if key not in seen:seen.add(key);rows.append(item)
        return rows
    def by_id(self,session_id):
        for source in self.sources.values():
            value=source.by_id(session_id)
            if value:return value
        return None
    def close(self):
        for source in self.sources.values():source.close()
class StoredBindings:
    def __init__(self,store,*,spawn=None):self.store,self.spawn=store,spawn
    def __call__(self,platform,channel,thread):
        sessions=self.store.route_sessions()
        exact=[s for s in sessions if s.target==Target(platform,channel,thread)]
        if len(exact)==1:return exact[0]
        roots=[s for s in sessions if s.target==Target(platform,channel)]
        if len(roots)!=1:raise CortexError('session_route_not_unique',f'{platform}:{channel}:{thread}',category='routing')
        base=roots[0]
        if not thread or (platform!='slack' and base.config.get('session_scope','channel')=='channel'):return base
        # Slack has native thread identity; a legacy channel scope must not
        # funnel a newly admitted topic into the channel conversation.
        return self.spawn_session(base,Target(platform,channel,thread))

    def resolve(self,target):return self(target.platform,target.channel,target.thread)

    def spawn_session(self,base,target,model=None):
        if self.spawn:return self.spawn(base,target,model)
        from .sessions import derive_session
        return derive_session(self.store,base,target,model,session_id=base.session_id+':thread:'+str(target.thread),reuse_target=True)
