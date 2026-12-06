"""Validated declarations and one-way projections for admission and discovery."""
from __future__ import annotations

import json
from copy import deepcopy
import os
from pathlib import Path
import re

from .policy import permits_access

NAME = re.compile(r'[a-z][a-z0-9-]*\Z')
CONTROLLER = re.compile(r'(?:qq:[1-9][0-9]*|slack:[A-Z][A-Z0-9]+)\Z')
# Keep the original identity label for forwarding and audit. Authorization
# currently has just two default baselines, public and non-public.
TIERS = {'public': 0, 'semi_public': 1, 'private': 1}
INGRESS_KEYS = {'mount', 'upstream', 'upstream_path', 'public_denied_prefixes', 'allow_anonymous_health',
                'cancel_on_disconnect'}


def _keys(value, required, optional=frozenset()):
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise ValueError('Manifest has missing or unsupported fields')


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError('Invalid plugin or command name')
    return value


def _strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError('Expected a list of nonempty strings')
    return value


def controller_ids(value):
    if any(not CONTROLLER.fullmatch(item) for item in _strings(value)):
        raise ValueError('Invalid Controller ID')
    return value


def tier_from_config(cfg):
    return 'public' if cfg.get('public') else 'semi_public' if cfg.get('semi_public') else 'private'


def read_policy(path):
    try:
        value = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return {}
    _keys(value, {'controllers'})
    if not isinstance(value['controllers'], dict):
        raise ValueError('Expected Controller policies')
    for identity, rules in value['controllers'].items():
        controller_ids([identity])
        _keys(rules, set(), {'allow', 'deny'})
        for field in ('allow', 'deny'):
            for selector in _strings(rules.get(field, [])):
                for part in selector.split(':', 1):
                    _name(part)
    return value


def authorize_plugin(plugin, *, controller_id, tier, command=None, args=None, policy=None):
    """Controller deny wins; per-operation minimum tier cannot be overridden.

    For a command covered by operations, the selector must be the first native
    CLI argument (including for --help). Unclassified selectors fail closed.
    """
    if tier not in TIERS or not isinstance(controller_id, str) or not CONTROLLER.fullmatch(controller_id):
        return False, 'invalid_caller'
    if not plugin['enabled'] or controller_id in plugin.get('denied_controllers', ()):
        return False, 'denied'
    name = plugin['name']
    rules = (policy or {}).get('controllers', {}).get(controller_id, {})
    allow, deny = rules.get('allow', ()), rules.get('deny', ())
    if name in deny:
        return False, 'denied'
    explicitly_allowed = controller_id in plugin.get('allowed_controllers', ()) or name in allow
    operations = plugin.get('operations', {})
    if command is None:
        for cmd in plugin['commands']:
            if any(value['command'] == cmd['bin'] for value in operations.values()):
                choices = ([value['subcommand']] for value in operations.values() if value['command'] == cmd['bin'])
            else:
                choices = ([],)
            if any(authorize_plugin(plugin, controller_id=controller_id, tier=tier, policy=policy,
                                    command=cmd['bin'], args=choice)[0] for choice in choices):
                return True, 'allowed'
        return False, 'denied'
    entry = next((cmd for cmd in plugin['commands'] if command in (cmd['bin'], *cmd['aliases'])), None)
    if entry is None:
        return False, 'unregistered_command'
    options = {k: v for k, v in operations.items() if v['command'] == entry['bin']}
    if options:
        if command != entry['bin']:
            return False, 'unregistered_operation'
        selector = (args or [''])[0]
        op = next((key for key, value in options.items() if value['subcommand'] == selector), None)
        if op is None:
            return False, 'unregistered_operation'
        rule = f'{name}:{op}'
        access = permits_access(plugin['access'], tier, TIERS, explicitly_allowed,
                                minimum=options[op]['access'], operation_grant=rule in allow,
                                operation_denied=rule in deny, allow_tier_override=True)
    else:
        access = permits_access(plugin['access'], tier, TIERS, explicitly_allowed,
                                allow_tier_override=True)
    return (True, 'allowed') if access else (False, 'denied')


def effective_plugins(plugins, *, controller_id, tier, policy=None):
    result = []
    for plugin in plugins:
        def allowed(command, args):
            return authorize_plugin(plugin, controller_id=controller_id, tier=tier, policy=policy,
                                    command=command, args=args)[0]

        operations = plugin.get('operations', {})
        scoped_commands = {op['command'] for op in operations.values()}
        visible = {key: op for key, op in operations.items() if allowed(op['command'], [op['subcommand']])}
        visible_commands = {op['command'] for op in visible.values()}
        cmds = [{**cmd, 'aliases': []} if cmd['bin'] in scoped_commands else cmd
                for cmd in plugin['commands'] if cmd['bin'] in visible_commands or
                (cmd['bin'] not in scoped_commands and allowed(cmd['bin'], []))]
        if cmds:
            result.append({**deepcopy(plugin), 'commands': deepcopy(cmds), 'operations': deepcopy(visible)})
    return result


def scan(root):
    plugins = []
    used = set()
    for file in sorted(Path(root).glob('*/plugin.json')):
        if file.is_symlink() or file.parent.is_symlink():
            raise ValueError('Plugin declarations must reside in the tools directory')
        try:
            manifest = json.loads(file.read_text(encoding='utf-8'))
            _keys(manifest, {'schema_version', 'name', 'access', 'enabled', 'commands', 'runtime'},
                  {'allowed_controllers', 'denied_controllers', 'keywords', 'category', 'doc', 'operations'})
            name = _name(manifest['name'])
            if name != file.parent.name or manifest['schema_version'] != 1:
                raise ValueError('Unexpected manifest name or version')
            if manifest['access'] not in {*TIERS, 'scoped'} or type(manifest['enabled']) is not bool:
                raise ValueError('Invalid access or enabled state')
            allowed = controller_ids(manifest.get('allowed_controllers', []))
            controller_ids(manifest.get('denied_controllers', []))
            if manifest['access'] == 'scoped' and not allowed:
                raise ValueError('Scoped access requires at least one allowed Controller')
            _strings(manifest.get('keywords', []))
            if 'category' in manifest:
                _strings([manifest['category']])
            if 'doc' in manifest:
                doc = Path(manifest['doc'])
                if (doc.is_absolute() or '..' in doc.parts or
                        not (file.parent / doc).resolve().is_relative_to(file.parent.resolve()) or
                        not (file.parent / doc).is_file()):
                    raise ValueError('Expected a usage document inside the plugin')
            runtime = manifest['runtime']
            _keys(runtime, {'kind'}, {'ingress', 'unit'})
            if runtime['kind'] == 'daemon':
                _keys(runtime.get('ingress'), {'mount', 'upstream'}, INGRESS_KEYS)
                if not isinstance(runtime.get('unit'), str) or not runtime['unit']:
                    raise ValueError('A daemon requires a runtime unit')
            elif runtime != {'kind': 'oneshot'}:
                raise ValueError('Invalid runtime')
            commands = manifest['commands']
            if not isinstance(commands, list) or not commands:
                raise ValueError('Expected nonempty commands')
            for cmd in commands:
                _keys(cmd, {'bin', 'entrypoint', 'aliases', 'summary'})
                primary = _name(cmd['bin'])
                if not primary.startswith('cortex-') or not isinstance(cmd['aliases'], list):
                    raise ValueError('Expected cortex- command and alias list')
                for alias in (primary, *cmd['aliases']):
                    if _name(alias) in used or alias == 'cortex-task':
                        raise ValueError('Duplicate or reserved command: ' + alias)
                    used.add(alias)
                if not isinstance(cmd['summary'], str) or not cmd['summary'].strip():
                    raise ValueError('Expected a help summary')
                entry = Path(cmd['entrypoint'])
                if entry.is_absolute() or '..' in entry.parts:
                    raise ValueError('Entrypoint must be inside its declared plugin')
                executable = (file.parent / entry).resolve(strict=True)
                if not executable.is_relative_to(file.parent.resolve()) or not executable.is_file() or not os.access(executable, os.X_OK):
                    raise ValueError('Entrypoint is not executable within its declared plugin')
                cmd['target'] = str(executable)
            operations = manifest.get('operations', {})
            if not isinstance(operations, dict):
                raise ValueError('Expected operations mapping')
            selectors = set()
            for key, operation in operations.items():
                _name(key)
                _keys(operation, {'command', 'subcommand', 'access'}, {'summary', 'path'})
                selector = (operation['command'], _name(operation['subcommand']))
                if (selector[0] not in {cmd['bin'] for cmd in commands} or selector in selectors
                        or operation['access'] not in TIERS):
                    raise ValueError('Invalid or ambiguous operation')
                selectors.add(selector)
                if 'summary' in operation:
                    _strings([operation['summary']])
                if 'path' in operation:
                    route = operation['path']
                    if not isinstance(route, str) or not route.startswith('/') or route.startswith('//'):
                        raise ValueError('Operation path must be publication-relative')
            plugins.append({**manifest, 'directory': str(file.parent.absolute())})
        except (TypeError, OSError, ValueError) as exc:
            raise ValueError(f'{file}: {exc}') from exc
    return plugins


def read_index(root, *, index=None):
    if index is not None and Path(index).is_file():
        return json.loads(index.read_bytes())['plugins']
    return scan(root)


def commands(plugins, *, access=None, active=True):
    for plugin in plugins:
        if access and plugin['access'] != access or active and not plugin['enabled']:
            continue
        for command in plugin['commands']:
            yield plugin, command


def provider(plugin, *, controller_acl=False, policy=None):
    result = {**plugin['runtime']['ingress'], 'schema_version': 1, 'name': plugin['name'],
              'access': plugin['access'], 'enabled': plugin['enabled']}
    allowed = set(plugin.get('allowed_controllers', ()))
    denied = set(plugin.get('denied_controllers', ()))
    name = plugin['name']
    for identity, rules in (policy or {}).get('controllers', {}).items():
        if any(rule.startswith(name + ':') for key in ('allow', 'deny') for rule in rules.get(key, ())):
            raise ValueError(f'{name}: publication schema cannot represent per-operation policy')
        if name in rules.get('allow', ()):
            allowed.add(identity)
        if name in rules.get('deny', ()):
            denied.add(identity)
    if controller_acl:
        result.update(allowed_controllers=sorted(allowed - denied), denied_controllers=sorted(denied))
        # Preserve a nonempty scoped declaration even when all entries are denied.
        if plugin['access'] == 'scoped' and not result['allowed_controllers']:
            result['allowed_controllers'] = sorted(allowed)
    elif plugin['access'] not in {'public', 'private'} or allowed or denied:
        raise ValueError(f"{plugin['name']}: Controller ACL requires an upgraded ingress")
    return result


def uses_shared_launcher(plugin, policy=None):
    name = plugin['name']
    return (plugin['access'] in ('public', 'private') and not plugin.get('operations')
            and not plugin.get('denied_controllers') and not any(
                selector.partition(':')[0] == name
                for rules in (policy or {}).get('controllers', {}).values()
                for field in ('allow', 'deny') for selector in rules.get(field, ())))


def links(plugins, task_entry, *, policy=None, controllers=(), admin_entry):
    result = {'public': {}, 'private': {'cortex-plugin': str(admin_entry)}}
    for plugin, command in commands(plugins):
        if not uses_shared_launcher(plugin, policy):
            continue  # Conditional grants are enforced at the host bridge, not PATH.
        for name in (command['bin'], *command['aliases']):
            result[plugin['access']][name] = command['target']
    for identity, tier in controllers:
        if identity is None:
            continue
        for plugin, cmd in commands(effective_plugins(plugins, controller_id=identity, tier=tier, policy=policy)):
            if cmd['bin'] in result['public'] or cmd['bin'] in result['private']:
                continue
            result.setdefault('controllers/' + identity, {}).update(
                {name: cmd['target'] for name in (cmd['bin'], *cmd['aliases'])})
    result['public']['cortex-task'] = str(task_entry)
    return result
