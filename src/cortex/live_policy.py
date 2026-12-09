"""One policy authority and a commit guard shared by host-managed operations."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Protocol

from .files import atomic_write_json
from .preferences.storage import config_lock

ORIGINS = frozenset({'owner', 'collaborator', 'observer', 'scheduled', 'public_frontend'})
PROTECTED = frozenset({'workspace', 'sandbox', 'credentials', 'owner', 'layout', 'report_target'})
_BEHAVIOR = {'require_mention': bool, 'bare_media_policy': str, 'debounce_ms': int,
             'commentary_projection': bool, 'reply_mode': str, 'ack_reaction': str,
             'model': str, 'effort': str, 'notice_projection': str}
_OBSERVE = {'enabled': bool, 'settle_seconds': int, 'max_batch_wait_seconds': int, 'cooldown_seconds': int}


@dataclass(frozen=True)
class OriginLease:
    turn_origin: str
    platform: str
    channel: str
    subject: str
    capabilities: tuple[str, ...]

    def __post_init__(self):
        if (self.turn_origin not in ORIGINS or not self.platform or not self.channel or not self.subject
                or isinstance(self.capabilities, str)
                or not all(isinstance(cap, str) and cap for cap in self.capabilities)):
            raise ValueError('invalid host origin lease')
        object.__setattr__(self, 'capabilities', tuple(self.capabilities))

    def encode(self):
        return {**asdict(self), 'capabilities': list(self.capabilities)}


class ActionAuthorizer(Protocol):
    def require(self, lease: OriginLease, capability: str, *, target=None, readonly=False) -> None: ...


def _validate(block, fields):
    if not isinstance(block, dict):
        raise ValueError('invalid policy block')
    for key, value in block.items():
        if key in _BEHAVIOR:
            if type(value) is not _BEHAVIOR[key] or (type(value) is int and value < 0):
                raise ValueError(f'invalid policy value for {key}')
            if key == 'notice_projection' and value not in {'local_only', 'user_summary'}:
                raise ValueError('invalid notice projection')
        elif key == 'capabilities':
            if not isinstance(value, dict) or any(origin not in ORIGINS for origin in value):
                raise ValueError('invalid capability origins')
            for subjects in value.values():
                if (not isinstance(subjects, dict)
                        or any(not subject or not isinstance(caps, list)
                               or not all(isinstance(cap, str) and cap for cap in caps)
                               for subject, caps in subjects.items())):
                    raise ValueError('invalid subject capabilities')
        elif key == 'observe':
            if (not isinstance(value, dict)
                    or any(k not in _OBSERVE or type(v) is not _OBSERVE[k] or (type(v) is int and v < 0)
                           for k, v in value.items())):
                raise ValueError('invalid observe policy')
        elif key in fields:
            from jsonschema import ValidationError
            try:
                fields[key].validate(value)
            except ValidationError:
                raise ValueError(f'invalid policy value for {key}') from None
        else:
            raise ValueError('protected or unsupported policy field')


def _decode(raw, fields):
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {'version', 'groups'}
            or type(data['version']) is not int or data['version'] < 1 or not isinstance(data['groups'], dict)):
        raise ValueError('invalid live policy')
    for key, block in data['groups'].items():
        if not key.partition(':')[0] or not key.partition(':')[2]:
            raise ValueError('canonical platform:channel required')
        _validate(block, fields.get(key.partition(':')[0], {}))
    return data


class LivePolicy:
    """Atomic file is authoritative. A DB projection is never consulted for grants."""
    def __init__(self, path, *, platforms=()):
        from copy import deepcopy
        from jsonschema import Draft202012Validator
        from referencing import Registry
        from .platform_registry import PolicyField, activate

        self.path = Path(path).resolve()
        self._fields = {}
        for platform in platforms:
            adapter = activate(platform)
            if adapter is None:
                raise ValueError(f'unknown policy platform: {platform}')
            fields = {}
            for name, field in adapter.policy_fields.items():
                if (not isinstance(name, str) or not name.startswith(platform + '.')
                        or any(not component for component in name.split('.'))
                        or not isinstance(field, PolicyField)):
                    raise ValueError(f'invalid policy field registration for {platform}')
                schema = deepcopy(field.value_schema)
                Draft202012Validator.check_schema(schema)
                fields[name] = Draft202012Validator(schema, registry=Registry())
            self._fields[platform] = fields
        self._signature = None
        self._good = None

    @contextmanager
    def locked(self):
        with config_lock(self.path):
            yield

    def _read(self):
        try:
            with self.path.open('rb') as source:
                stat = os.fstat(source.fileno())
                signature = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                if signature != self._signature:
                    candidate = _decode(source.read(), self._fields)
                    if self._good and (candidate['version'] < self._good['version']
                            or (candidate['version'] == self._good['version'] and candidate != self._good)):
                        return self._good, False
                    self._good = candidate
                    self._signature = signature
            return self._good, True
        except (OSError, ValueError, TypeError):
            return self._good, False

    def behavior(self, target):
        with self.locked():
            snapshot, current = self._read()
            group = snapshot['groups'].get(f'{target.platform}:{target.channel}', {}) if snapshot else {}
        # Never fall back to stale capabilities or observation activation.
        from copy import deepcopy
        return deepcopy({k: v for k, v in group.items()
                         if k != 'capabilities' and (current or k != 'observe')})

    def _require(self, lease, capability, *, target=None, readonly=False):
        if (capability not in lease.capabilities
                or (lease.turn_origin == 'observer' and not readonly)
                or (target is not None and (target.platform, target.channel) != (lease.platform, lease.channel))):
            raise PermissionError('task_capability_denied')
        snapshot, current = self._read()
        if not current:
            raise PermissionError('task_policy_unavailable')
        group = snapshot['groups'].get(f'{lease.platform}:{lease.channel}', {})
        subjects = group.get('capabilities', {}).get(lease.turn_origin, {})
        if capability not in subjects.get(lease.subject, subjects.get('*', [])):
            raise PermissionError('task_capability_denied')

    def require(self, lease, capability, *, target=None, readonly=False):
        with self.locked():
            self._require(lease, capability, target=target, readonly=readonly)

    @contextmanager
    def commit(self, lease, capability, *, target=None, readonly=False):
        """Serialize short synchronous commits with policy changes, not long I/O."""
        with self.locked():
            self._require(lease, capability, target=target, readonly=readonly)
            yield


class PolicyProjectionPending(RuntimeError):
    """The authority committed; reconcile the projection rather than writing again."""
    def __init__(self, version):
        self.version = version
        super().__init__(f'live policy {version} is authoritative; database projection pending')


def policy_from_config(config):
    path = config.get('live_policy_file')
    return LivePolicy(path, platforms=config.get('live_policy_platforms', ())) if path else None


class PolicyWriter:
    def __init__(self, policy, db: sqlite3.Connection):
        self.policy, self.db = policy, db
        self.db.execute("""CREATE TABLE IF NOT EXISTS live_policy_commits(
                          version INTEGER PRIMARY KEY, document TEXT NOT NULL, observed REAL NOT NULL)""")

    def _project(self, snapshot):
        self.db.execute('INSERT OR REPLACE INTO live_policy_commits VALUES(?,?,?)',
                        (snapshot['version'], json.dumps(snapshot, ensure_ascii=False), time.time()))

    def reconcile(self):
        with self.policy.locked():
            snapshot, current = self.policy._read()
            if not current:
                raise ValueError('live_policy_unavailable')
        self._project(snapshot)
        return snapshot['version']

    def publish(self, groups, *, expected_version):
        snapshot = _decode(json.dumps({'version': expected_version+1, 'groups': groups}, allow_nan=False),
                           self.policy._fields)
        with self.policy.locked():
            prior, current = self.policy._read()
            if not current and (prior is not None or self.policy.path.exists() or self.db.execute(
                    'SELECT 1 FROM live_policy_commits LIMIT 1').fetchone()):
                raise ValueError('live_policy_unavailable')
            if expected_version != (prior['version'] if prior else 0):
                raise ValueError('live_policy_conflict')
            atomic_write_json(self.policy.path, snapshot, mode=0o600)
        # An Inbox transaction can hold the DB writer while waiting on policy.
        # Project after the authority is committed and the policy lock released.
        try:
            self._project(snapshot)
        except sqlite3.Error as exc:
            raise PolicyProjectionPending(snapshot['version']) from exc
        return snapshot['version']
