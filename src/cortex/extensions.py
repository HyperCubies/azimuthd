"""Explicit, process-local component bindings from an operator deployment."""
from importlib import import_module
from packaging.version import InvalidVersion, Version

from . import __version__


class ExtensionError(RuntimeError):
    pass


def _version_release(value, name, field):
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ExtensionError(f'{name}: {field} is invalid')
    try:
        release = Version(value).release
    except InvalidVersion as exc:
        raise ExtensionError(f'{name}: {field} is invalid') from exc
    if len(release) < 2:
        raise ExtensionError(f'{name}: {field} is invalid')
    return release


def _compatible_release(candidate_release, core_release):
    if core_release[0] == 0:
        return candidate_release[:2] == core_release[:2]
    return candidate_release[0] == core_release[0]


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
    binding_release = _version_release(spec['version'], name, 'binding version')
    core_release = _version_release(__version__, name, 'Core version')
    if not _compatible_release(binding_release, core_release):
        raise ExtensionError(f'{name}: binding version must be compatible with Core {__version__}')
    try:
        module = import_module(spec['module'])
    except (ImportError, OSError) as exc:
        raise ExtensionError(f'{name}: configured extension could not be loaded') from exc
    extension_release = _version_release(getattr(module, 'CORE_VERSION', None), name,
                                         'extension version')
    if not _compatible_release(extension_release, core_release):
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
