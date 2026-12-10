"""Southbound extension contract. Installing an entry point does not start it."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
import tomllib
from typing import Callable, Protocol, Sequence

from .contracts import CortexError, Emit, InputBox, InputItem, InterruptResult, Session, TurnResult

GROUP = 'cortex.harnesses'
SOURCE_PROJECT = '_cortex_source_project.toml'


class HarnessRun(Protocol):
    """One session's execution owner, reused only on the same native route.

    Emit started with the actual native ID and consumed only with native input
    evidence. Report errors as CortexError; uncertain input must not be replayed.
    Interrupt/close must settle or reap native work, not just stop reading it.
    """
    native_session_id: str | None
    side_effects: bool
    output_seen: bool

    async def run(self, session: Session, box: InputBox, emit: Emit) -> TurnResult: ...
    async def steer(self, turn_id: str, items: Sequence[InputItem]) -> None: ...
    async def interrupt(self, turn_id: str) -> InterruptResult: ...
    def uncertain_steer_ids(self, turn_id: str) -> frozenset[str] | None: ...
    async def close(self) -> None: ...


@dataclass(frozen=True)
class ForkPoint:
    """Native evidence for an input or an assistant point, not an IM message."""
    input_id: str | None
    turn_id: str | None
    input_ids: tuple[str, ...]
    item_id: str
    text: str


class HarnessFactory(Protocol):
    def __call__(self, *, transcriber=None) -> HarnessRun: ...


class NativeFork(Protocol):
    async def __call__(self, session: Session, point: ForkPoint, *, request_key: str,
                       lease_values: tuple[str, ...]) -> str: ...


class HarnessAdapter(Protocol):
    """A lazy entry-point object named by its packaging entry, not by its class."""
    @property
    def create(self) -> HarnessFactory:
        """Construct an owner (accepts keyword transcriber=None)."""
        ...

    @property
    def prepare_local(self) -> Callable[[Session], Session] | None: ...

    @property
    def local_failure_uncertain(self) -> bool: ...

    @property
    def fork(self) -> NativeFork | None:
        """Fork from verified native evidence, or None if not supported."""
        ...


@dataclass(frozen=True)
class HarnessRegistration:
    """Convenience value for implementing HarnessAdapter."""
    create: HarnessFactory
    prepare_local: Callable[[Session], Session] | None = None
    fork: NativeFork | None = None
    local_failure_uncertain: bool = True


def source_entries(document):
    return tomllib.loads(document.decode('utf-8')).get('project', {}).get('entry-points', {}).get(GROUP, {})


def names():
    """List declarations without importing backends."""
    return tuple(_extensions())


@lru_cache(maxsize=1)
def _extensions():
    # A worker generation pins its own declarations as well as adapter code.
    # A source checkout likewise wins over stale built-ins in a local venv.
    pinned = getattr(__loader__, 'image', None)
    if pinned is not None:
        try:
            source = source_entries(pinned.read_bytes(SOURCE_PROJECT))
        except FileNotFoundError:
            source = {}
    else:
        project = Path(__file__).resolve().parents[2] / 'pyproject.toml'
        source = (source_entries(project.read_bytes()) if project.is_file() and
                  project.parent / 'src/cortex/harness_registry.py' == Path(__file__).resolve() else {})
    found = {}
    for ep in entry_points(group=GROUP):
        if ep.name in source:
            continue
        if ep.name in found:
            # Never choose an external adapter based on installation order.
            found[ep.name] = None
        else:
            found[ep.name] = ep
    found.update({name: EntryPoint(name, value, GROUP) for name, value in source.items()})
    return found


@lru_cache(maxsize=None)
def get(name: str) -> HarnessAdapter | None:
    entries = _extensions()
    if name not in entries:
        return None
    ep = entries[name]
    if ep is None:
        raise CortexError('duplicate_harness', name, category='configuration')
    try:
        adapter = ep.load()
        if not callable(adapter.create):
            raise TypeError('create is not callable')
    except Exception as exc:
        raise CortexError('invalid_harness_adapter', name, category='configuration') from exc
    return adapter


async def fork_native(session: Session, point: ForkPoint, *, request_key: str,
                      lease_values: tuple[str, ...] = ()) -> str:
    adapter = get(session.harness)
    operation = getattr(adapter, 'fork', None)
    if operation is None:
        raise CortexError('fork_native_backend_unavailable', category='harness')
    return await operation(session, point, request_key=request_key, lease_values=lease_values)
