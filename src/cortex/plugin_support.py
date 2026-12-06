"""Bind the Core plugin registry to the configured host paths."""
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from cortex import paths
from cortex.plugins import host_registry

_STATE = paths.resolve_state_dir()
CENTER = paths.resolve_shared_center_root() or _STATE
_TOOLS = CENTER / 'tools'
PLUGIN_BIN = _STATE / 'plugins-bin'
PRIVATE_PLUGINS = str(PLUGIN_BIN / 'private')
PUBLIC_PLUGINS = str(PLUGIN_BIN / 'public')


def _read_index(root=_TOOLS):
    return host_registry.read_index(
        root, index=_STATE / 'plugins-index.json' if Path(root).resolve() == _TOOLS.resolve() else None,
    )


def registry():
    if not _TOOLS.is_dir():
        return None
    return SimpleNamespace(
        read_index=_read_index,
        read_policy=partial(host_registry.read_policy, _STATE / 'plugin-policy.json'),
        commands=host_registry.commands,
        tier_from_config=host_registry.tier_from_config,
        effective_plugins=host_registry.effective_plugins,
        authorize_plugin=host_registry.authorize_plugin,
        uses_shared_launcher=host_registry.uses_shared_launcher,
        provider=host_registry.provider,
    )
