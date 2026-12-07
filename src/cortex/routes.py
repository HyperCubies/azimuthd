"""Unified declarative route table with fail-safe mtime_ns hot reload."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from typing import Any

from .contracts import Session, Target, CortexError


def _empty_table() -> dict[str, Any]:
    return {
        'schema_version': 1,
        'defaults': {},
        'slack': {'channels': {}, 'default_workspace': None},
        'qq': {'groups': {}},
    }


VALID_SCHEMA_VERSIONS = {1, 2, 'v1', '2026-11-03-cortex-routes-v1'}


def validate_routes_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('routes.json requires a JSON object')
    sv = raw.get('schema_version', 1)
    if sv not in VALID_SCHEMA_VERSIONS:
        raise ValueError(f'routes.json unsupported schema_version={sv!r}')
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
    default_slack_home = (defaults.get('slack') or {}).get('codex_home') if isinstance(defaults.get('slack'), dict) else None
    norm_channels: dict[str, dict[str, Any]] = {}
    for cid, entry in channels.items():
        if not isinstance(entry, dict) or not entry.get('workspace'):
            raise ValueError(f'slack channel {cid} missing workspace')
        _validate_generation(entry)
        ch = dict(entry)
        if not ch.get('codex_home') and default_slack_home:
            ch['codex_home'] = default_slack_home
        norm_channels[str(cid)] = ch
    norm_groups: dict[str, dict[str, Any]] = {}
    for gid, entry in groups.items():
        if not isinstance(entry, dict):
            raise ValueError(f'qq group {gid} must be an object')
        if str(entry.get('group_id') or gid) != str(gid):
            raise ValueError(f'qq group {gid} mismatched group_id')
        if entry.get('archive_only') is True:
            account = str(entry.get('archive_expected_self_id') or '')
            if not account.isdecimal() or int(account) <= 0:
                raise ValueError(f'qq archive group {gid} requires archive_expected_self_id')
            norm_groups[str(gid)] = {**entry, 'group_id': str(gid), 'enabled': False}
            continue
        if entry.get('scope') not in {'private', 'public'}:
            raise ValueError(f'qq group {gid} requires scope in private|public')
        mode = entry.get('session_mode') or ('per_request' if entry['scope'] == 'public' else 'persistent')
        if mode not in {'persistent', 'per_request'}:
            raise ValueError(f'qq group {gid} requires session_mode in persistent|per_request')
        _validate_generation(entry)
        if entry.get('workspace_generation') and (entry['scope'] != 'private' or mode != 'persistent'):
            raise ValueError('QQ workspace_generation requires a private persistent route')
        if not entry.get('workspace'):
            raise ValueError(f'qq group {gid} missing workspace')
        norm_groups[str(gid)] = {**entry, 'group_id': str(gid), 'session_mode': mode}
    slack = {**slack, 'channels': norm_channels}
    qq = {**qq, 'groups': norm_groups}
    platforms.update(slack=slack, qq=qq)
    return {
        **raw,
        'platforms': platforms,
        'schema_version': sv,
        'defaults': defaults,
        'slack': slack,
        'qq': qq,
    }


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

    def __init__(self, path: str | Path, *, store=None):
        self.path = Path(path)
        self.store = store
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
            parsed = validate_routes_payload(json.loads(self.path.read_text(encoding='utf-8')))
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
