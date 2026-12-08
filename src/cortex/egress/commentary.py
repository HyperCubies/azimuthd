"""Project trusted assistant commentary, never tool output or user text."""
from __future__ import annotations

from dataclasses import dataclass
import json
import unicodedata


def _normalized(text):
    return ' '.join(unicodedata.normalize('NFC', text).split())


@dataclass(frozen=True)
class CommentarySource:
    session_id: str
    turn_id: str
    sequence: int

    @property
    def key(self):
        return 'commentary:' + json.dumps([self.session_id, self.turn_id, self.sequence], separators=(',', ':'))


class CommentaryProjection:
    """Upsert/retract is optional; append-only sinks defer until final coverage.

    Pass only admitted activity events from the host worker. Sink calls use the
    stable source key and must be idempotent across transport retries.
    """
    def __init__(self, session_id, turn_id, sink, *, enabled):
        self.identity = session_id, turn_id
        self.sink = sink
        self.enabled = enabled
        self._items = {}
        self._visible = set()
        self._closed = False

    async def observe(self, event):
        if self._closed or not self.enabled():
            return
        if ((event.get('session_id'), event.get('turn_id')) != self.identity
                or event.get('kind') != 'commentary' or event.get('final')):
            return
        sequence = event.get('sequence')
        text = event.get('text')
        if type(sequence) is not int or not isinstance(text, str) or not _normalized(text):
            return
        normalized = _normalized(text)
        item = self._items.get(sequence)
        if item is not None and item != text:
            return  # A source ID cannot be rebound to different text.
        if item is None and normalized in map(_normalized, self._items.values()):
            return
        self._items[sequence] = text
        if callable(getattr(self.sink, 'retract', None)) and sequence not in self._visible:
            await self.sink.upsert(CommentarySource(*self.identity, sequence), text)
            self._visible.add(sequence)

    async def finish(self, final_text, *, quiet=False):
        if self._closed:
            return
        final = _normalized(final_text)
        for sequence, text in self._items.items():
            source = CommentarySource(*self.identity, sequence)
            covered = quiet or not self.enabled() or _normalized(text) in final
            if covered and sequence in self._visible:
                await self.sink.retract(source)
                self._visible.remove(sequence)
            elif not covered and sequence not in self._visible:
                await self.sink.upsert(source, text)
                self._visible.add(sequence)
        self._closed = True



def for_turn(store, session, turn_id, policy_path):
    """Construct a projection only for a declared adapter sink and current policy."""
    from ..contracts import Target
    from ..live_policy import LivePolicy
    from ..managed_actions import issued_origin, managed
    from ..platform_registry import activate

    if not (policy_path and managed(session)) or session.config.get('observation'):
        return None
    adapter = activate(session.target.platform)
    if not adapter or not adapter.commentary_sink:
        return None
    turn = store.active_turn(session.session_id)
    if not turn or turn['turn_id'] != turn_id:
        return None
    target = Target(**json.loads(turn['target'])) if turn['target'] else session.target
    policy = LivePolicy(policy_path)
    lease = issued_origin(store, session, turn_id)
    if lease is None:
        return None

    def check_commit():
        if issued_origin(store, session, turn_id) != lease:
            raise PermissionError('task_capability_denied')
        policy.require(lease, 'reply.commentary', target=target)
        if not policy.behavior(target).get('commentary_projection', False):
            raise PermissionError('task_capability_denied')

    def enabled():
        try:
            check_commit()
            return True
        except PermissionError:
            return False

    return CommentaryProjection(session.session_id, turn_id,
                                adapter.commentary_sink(target, check_commit), enabled=enabled)
