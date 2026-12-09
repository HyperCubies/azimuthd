"""Platform extension contract. Core imports do not activate adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
import tomllib
from typing import Callable, Mapping


@dataclass(frozen=True)
class PolicyField:
    """A behavior-only JSON Schema (Draft 2020-12), owned by one adapter."""
    value_schema: dict


@dataclass(frozen=True)
class PlatformAdapter:
    name: str
    validate_routes: Callable | None = None
    bind_root: Callable | None = None
    continuation: Callable | None = None
    integration_bindings: Callable | None = None
    normalize_route: Callable | None = None
    check_route: Callable | None = None
    discover_routes: Callable | None = None
    configure_route: Callable | None = None
    mount_task_controls: Callable | None = None
    # Explicit platform-owned factories; Core never discovers a credential or
    # imports a private adapter by guessing a deployment's platform name.
    task_operations: Callable | None = None
    commentary_sink: Callable | None = None
    # receipt name -> (configuration key, callable(source configuration, epoch))
    ticks: Mapping[str, tuple[str, Callable]] = field(default_factory=dict)
    policy_fields: Mapping[str, PolicyField] = field(default_factory=dict)
    # Host-owned resolution from the current binding to a scheduled session.
    job_binding: Callable | None = None
    display_references: Callable | None = None
    resolve_display_ref: Callable | None = None
    present_human: Callable | None = None
    member_preferences: Callable | None = None


_registry = {name: PlatformAdapter(name) for name in ('mock', 'cli', 'slack', 'qq')}


@lru_cache(maxsize=1)
def _extensions():
    group = 'cortex.platforms'
    found = {ep.name: ep for ep in entry_points(group=group)}
    # Uninstalled source checkout: use the same declarations as the wheel.
    project = Path(__file__).resolve().parents[2] / 'pyproject.toml'
    if project.is_file() and (project.parent/'src/cortex/platform_registry.py').resolve() == Path(__file__).resolve():
        entries = tomllib.loads(project.read_text()).get('project', {}).get('entry-points', {}).get(group, {})
        found.update({name: EntryPoint(name, value, group) for name, value in entries.items()})
    return found


def register(adapter: PlatformAdapter):
    if not adapter.name:
        raise ValueError('platform name is required')
    _registry[adapter.name] = adapter
    return adapter


def get(name):
    return _registry.get(name)


def extension_modules(names):
    """Resolve declared module names without loading or activating adapters."""
    installed = _extensions()
    return tuple(installed[name].module for name in names if name in installed)


def activate(name):
    current = get(name)
    if current is not None and current != PlatformAdapter(name):
        return current
    extension = _extensions().get(name)
    if extension:
        try:
            adapter = extension.load()
            if adapter.name != name:
                raise ValueError(f'platform entry point {name} returned a different platform')
            return register(adapter)
        except ModuleNotFoundError as exc:
            if exc.name != extension.module.partition('.')[0]:
                raise
    return get(name)


def adapters():
    return tuple(_registry.values())
