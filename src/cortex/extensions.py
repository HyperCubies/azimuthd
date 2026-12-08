"""Explicit, process-local component bindings from an operator deployment."""
from importlib import import_module

from . import __version__


class ExtensionError(RuntimeError):
    pass


def component(config, name):
    """Load only the module explicitly bound to this hook; no entry-point scan.

    Configured bindings are required. An absent key means the feature was not
    requested; callers which accept legacy feature flags must pass required=True
    through require_component rather than silently dropping the old feature.
    """
    bindings = config.get('extensions', {})
    if not isinstance(bindings, dict):
        raise ExtensionError(f'{name}: extensions must be a mapping')
    if name not in bindings:
        return None
    spec = bindings[name]
    if (not isinstance(spec, dict) or set(spec) != {'module', 'version'}
            or not isinstance(spec.get('module'), str) or not spec['module']):
        raise ExtensionError(f'{name}: expected an explicit module and version')
    if spec['version'] != __version__:
        raise ExtensionError(f'{name}: binding version must match Core {__version__}')
    try:
        module = import_module(spec['module'])
    except (ImportError, OSError) as exc:
        raise ExtensionError(f'{name}: configured extension could not be loaded') from exc
    if getattr(module, 'CORE_VERSION', None) != __version__:
        raise ExtensionError(f'{name}: extension does not match Core {__version__}')
    return module


def require_component(config, name, *, required):
    module = component(config, name)
    if required and module is None:
        raise ExtensionError(f'{name}: explicit extension binding required')
    return module


def hook(module, name, method):
    callback = getattr(module, method, None)
    if not callable(callback):
        raise ExtensionError(f'{name}: extension does not implement {method}')
    return callback
