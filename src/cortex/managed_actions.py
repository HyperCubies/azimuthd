"""Host-side bridge between admitted turns, LivePolicy and adapter operations."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
import inspect
import json
from pathlib import Path
from typing import Callable

from .contracts import Target, part_media_paths
from .live_policy import OriginLease


def managed(session):
    return 'managed_capabilities' in session.config


class QQActionAuthorizer:
    """The QQ route writer supplies its fresh Inbox principal under transaction."""
    def __init__(self, policy):
        self.policy = policy

    @contextmanager
    def hold(self, *, lease, group, actor, capability):
        try:
            origin = OriginLease(**lease['context']['origin_lease'])
        except (KeyError, TypeError, ValueError):
            raise PermissionError('task_capability_denied') from None
        if (self.policy is None
                or (origin.turn_origin, origin.platform, origin.channel, origin.subject)
                != ('owner', 'qq', group, actor)):
            raise PermissionError('task_capability_denied')
        with self.policy.commit(origin, capability, target=Target('qq', group)):
            yield


def admission_principal(row):
    # FIFO batching/steering uses the same trusted principal boundary as issue.
    facts = json.loads(row['source_context'] or '{}')
    return (row['kind'], row['actor'], facts.get('actor_role') if row['kind'] == 'user' else None)


def turn_identity(store, session, task_id):
    """Use durable adapter admission, never model args or quoted history."""
    rows = store.db.execute("""SELECT kind,actor,source_context FROM inbox
                             WHERE turn_id=? AND session_id=? AND control IS NULL
                               AND coalesce(disposition,'')<>'steer_rejected'""",
                            (task_id, session.session_id)).fetchall()
    configured = session.config.get('managed_origin')
    if configured == 'observer' and rows and all(r['kind'] == 'observation' for r in rows):
        return 'observer', str(session.config.get('managed_subject') or 'observer')
    if configured == 'scheduled' and rows and all(r['kind'] == 'automatic' for r in rows):
        return 'scheduled', str(session.config.get('managed_subject') or 'scheduled')
    if configured in {'observer', 'scheduled'}:
        return 'collaborator', 'unverified'
    if rows and all(r['kind'] == 'user' and r['actor'] == rows[0]['actor'] and r['actor'] for r in rows):
        subject = rows[0]['actor']
        if session.config.get('public') or configured == 'public_frontend':
            return 'public_frontend', subject
        roles = {json.loads(r['source_context'] or '{}').get('actor_role') for r in rows}
        if session.target.platform == 'qq':
            from .update.im_commands import owner
            if roles == {'owner'} and owner(session.config, subject, platform='qq'):
                return 'owner', subject
            return 'collaborator', subject
        owner = session.config.get('owner_user_id')
        if owner and subject == owner and roles == {'owner'}:
            return 'owner', subject
        return 'collaborator', subject
    return 'collaborator', 'unverified'


def make_lease(store, session, task_id):
    origin, subject = turn_identity(store, session, task_id)
    ceiling = session.config['managed_capabilities']
    if not isinstance(ceiling, dict):
        raise ValueError('managed_capabilities must map origin to capabilities')
    caps = ceiling.get(origin, ())
    if subject == 'unverified':
        caps = ()
    return OriginLease(origin, session.target.platform, session.target.channel, subject, caps)


@dataclass(frozen=True)
class ManagedOperation:
    capability: str
    handler: Callable
    readonly: bool = False
    description: str = ''
    input_schema: dict | None = None

    def __post_init__(self):
        if not self.capability or inspect.iscoroutinefunction(self.handler):
            raise ValueError('managed operations need a capability and a synchronous commit handler')


@dataclass(frozen=True)
class OperationContext:
    identity: OriginLease
    target: Target
    _admit: Callable | None

    def enqueue(self, key, parts):
        if self._admit is None:
            raise PermissionError('task_capability_denied')
        return self._admit(key, parts)


class ManagedActions:
    def __init__(self, store, policy, delivery):
        self.store, self.policy, self.delivery = store, policy, delivery

    def invoke(self, row, session, name, payload, operations):
        origin = row['context'].get('origin_lease')
        if not origin or not self.policy:
            raise PermissionError('task_capability_denied')
        lease = OriginLease(**origin)
        if turn_identity(self.store, session, row['task_id']) != (lease.turn_origin, lease.subject):
            raise PermissionError('task_capability_denied')
        target = Target(**(row['context'].get('default_target') or {
            'platform': session.target.platform, 'channel': session.target.channel, 'thread': session.target.thread}))
        if name == 'catalog':
            result = []
            for op, spec in operations.items():
                try:
                    self.policy.require(lease, spec.capability, target=target, readonly=spec.readonly)
                except PermissionError:
                    continue
                result.append({'operation': op, 'description': spec.description,
                               'input_schema': spec.input_schema or {'type': 'object'}})
            return {'operations': result}
        spec = operations.get(name)
        if not isinstance(spec, ManagedOperation):
            raise PermissionError('task_capability_denied')
        if spec.input_schema is not None:
            from jsonschema import ValidationError, validate
            try:
                validate(payload, spec.input_schema)
            except ValidationError:
                raise ValueError('invalid payload') from None

        def admit(key, parts):
            from .egress.service import Egress
            parts = tuple(parts)
            root = Path(session.workspace).resolve()
            for part in parts:
                for path in part_media_paths(part):
                    file = Path(path).resolve(strict=True)
                    if not file.is_relative_to(root) or not file.is_file():
                        raise PermissionError('task_capability_denied')
            return Egress(self.store).send(
                session.session_id, key, target, parts, source_target=target, prepared=False,
                request={'original_parts': [asdict(part) for part in parts], 'action_authority': {'origin': lease.encode(), 'capability': spec.capability}})

        # Match the route writer's Inbox → policy order. The policy
        # projection is not a grant and never locks Inbox under the file lock.
        with ExitStack() as guard:
            with self.store.tx():
                guard.enter_context(self.policy.commit(lease, spec.capability, target=target, readonly=spec.readonly))
                context = OperationContext(lease, target, None if spec.readonly else admit)
                # Re-read lifetime and admitted speaker under the same writer
                # lock as the commit; a steered or settled turn cannot race it.
                self.store.lease(row['token'])
                if (not self.store.db.execute(
                        "SELECT 1 FROM turns WHERE turn_id=? AND session_id=? AND state='running'",
                        (row['task_id'], session.session_id)).fetchone()
                        or turn_identity(self.store, self.store.session(session.session_id), row['task_id'])
                        != (lease.turn_origin, lease.subject)):
                    raise PermissionError('task_capability_denied')
                result = spec.handler(context, payload)
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError('managed handler returned an awaitable')
        self.delivery.wake.set()
        return result


def issued_origin(store, session, turn_id):
    """Read the minted ceiling; never refresh a queued grant from route defaults."""
    row = store.db.execute("""SELECT context FROM leases WHERE session_id=? AND task_id=?
                           AND json_type(context,'$.origin_lease')='object'
                           ORDER BY rowid DESC LIMIT 1""", (session.session_id, turn_id)).fetchone()
    if row:
        origin = OriginLease(**json.loads(row['context'])['origin_lease'])
        if (origin.turn_origin, origin.subject) == turn_identity(store, session, turn_id):
            return origin
    return None


def bound_final_authority(store, session, turn_id):
    """An automatic final is also a managed write; keep its original ceiling."""
    origin = issued_origin(store, session, turn_id)
    if origin and 'reply.final' in origin.capabilities:
        return {'origin': origin.encode(), 'capability': 'reply.final'}
    return None
