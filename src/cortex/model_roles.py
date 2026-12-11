"""Declarative model specs and resolution independent of IM and persistence."""
from __future__ import annotations

import re

ROLES = ('default', 'worker', 'fast', 'distill', 'review')
TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]*(?:\[1m\])?')
HARNESS = re.compile(r'[a-z][a-z0-9_]*')
FIELDS = ('model', 'effort', 'provider', 'executable', 'context_window', 'max_tokens', 'no_fallback')
DEFAULT_ROLES = {'default': {'harness': 'codex', 'model': 'default'},
                 **dict.fromkeys(('worker', 'distill', 'review'), 'role:default')}


def normalize_spec(value, *, legacy=False, harness='codex', effort=None):
    if isinstance(value, str):
        if value.startswith('role:'):
            if not HARNESS.fullmatch(value[5:]):
                raise ValueError('invalid model role reference')
            return value
        if re.match(r'^(?:oc|opencode):', value, re.I):
            value = value.replace(':', '/', 1)
        backend, sep, model = value.partition('/')
        backend = 'opencode' if backend.lower() in ('oc', 'opencode') else backend
        if sep and (not legacy or backend in ('codex', 'agy', 'dsh', 'claude', 'mock', 'gemini_api', 'deepseek_http', 'opencode')):
            value = {'harness': backend, 'model': model}
        elif legacy:
            value = {'harness': harness, 'model': value, **({'effort': effort} if effort else {})}
    if not isinstance(value, dict):
        raise ValueError('model must be role:<name>, <harness>/<model>, or a model object')
    if set(value) - {'harness', 'fallbacks', *FIELDS}:
        raise ValueError('unknown model spec field')
    if isinstance(value.get('harness'), str) and value['harness'].lower() in ('oc', 'opencode'):
        value = {**value, 'harness': 'opencode'}
    if not isinstance(value.get('harness'), str) or not HARNESS.fullmatch(value['harness']):
        raise ValueError('invalid model harness')
    if not isinstance(value.get('model'), str) or not TOKEN.fullmatch(value['model']):
        raise ValueError('invalid model name')
    for key in ('effort', 'provider', 'executable'):
        if key in value and value[key] is not None and (not isinstance(value[key], str) or not value[key]):
            raise ValueError(f'invalid model {key}')
    for key in ('max_tokens', 'context_window'):
        if key in value and value[key] is not None and (type(value[key]) is not int or value[key] <= 0):
            raise ValueError(f'invalid model {key}')
    if 'no_fallback' in value and type(value['no_fallback']) is not bool:
        raise ValueError('invalid model no_fallback')
    result = dict(value)
    if result['harness'].lower() in ('oc', 'opencode'):
        result['harness'] = 'opencode'
        if '/' in result['model'] and not result.get('provider'):
            result['provider'], result['model'] = result['model'].split('/', 1)
    if 'fallbacks' in value:
        if not isinstance(value['fallbacks'], list):
            raise ValueError('model fallbacks must be a list')
        result['fallbacks'] = [normalize_spec(v) for v in value['fallbacks']]
    return result


def resolve_spec(spec, roles, trail=()):
    if isinstance(spec, str):
        role = spec.removeprefix('role:')
        if role in trail:
            raise ValueError('model role cycle: ' + ' -> '.join((*trail, role)))
        if role not in roles:
            raise ValueError('unknown model role: ' + role)
        resolved, _ = resolve_spec(roles[role], roles, (*trail, role))
        return resolved, role
    primary = {k: v for k, v in spec.items() if k != 'fallbacks'}
    if 'fallbacks' in spec:
        chain = []
        for other in spec['fallbacks']:
            candidate, _ = resolve_spec(other, roles, trail)
            chain.append({k: v for k, v in candidate.items() if k != 'fallbacks'})
            chain.extend(candidate.get('fallbacks', []))
        primary['fallbacks'] = chain
    return primary, None


def resolve_effective_model(document, platform, channel, *, binding=None, override=None, available=None):
    """Return (spec, source, role); never move a bound native backend implicitly."""
    roles = document.get('model_roles') or DEFAULT_ROLES
    defaults = document.get('defaults', {}).get(platform) or {}
    section = document.get('platforms', {}).get(platform) or document.get(platform, {})
    from .platform_registry import activate
    surface = activate(platform)
    key = surface.route_collection if surface else 'routes'
    entry = section.get(key, {}).get(str(channel), section.get('default_workspace')) or {}
    choices = ((override, 'explicit'), (entry.get('model'), f'route:{platform}:{channel}'),
               (defaults.get('model'), f'defaults:{platform}'), ('role:default', 'model_roles:default'))
    if override is None and binding:
        role = binding.get('role')
        bound = {k: v for k, v in binding.items() if k in {'harness', 'fallbacks', *FIELDS}}
        if role in roles and not binding.get('pinned'):
            updated, _ = resolve_spec(roles[role], roles)
            # Provider is also part of native identity.
            if (updated['harness'], updated.get('provider')) == (bound['harness'], bound.get('provider')):
                bound = updated
        return bound, binding.get('source') or 'session', role
    for raw, source in choices:
        if raw is None:
            continue
        selected, role = resolve_spec(normalize_spec(raw), roles)
        if available is not None and not available(selected):
            for candidate in selected.get('fallbacks', []):
                if candidate.get('provider') == 'google-ai-plan' or (
                        candidate.get('harness') == 'opencode' and not candidate.get('provider')):
                    continue
                if available(candidate):
                    return candidate, source + ':fallback', role
        return selected, source, role
    raise AssertionError('default model role must resolve')


def make_binding(spec, source, role=None, *, pinned=False):
    return {**spec, 'source': source, 'role': role, 'pinned': pinned}


def as_choice(spec, source, role=None):
    """Bridge to existing executor/provider contracts (not the durable schema)."""
    return {**{k: v for k, v in spec.items() if k != 'harness'},
            'backend': spec['harness'], 'source': source, 'role': role}


def choice_spec(choice):
    return {**{k: v for k, v in choice.items() if k in {*FIELDS, 'fallbacks'}},
            'harness': choice.get('harness') or choice['backend']}


def role_spec(config, role):
    """Read a role snapshot supplied by the Core or return the portable default."""
    roles = config.get('model_roles') or DEFAULT_ROLES
    return resolve_spec('role:' + (role if role in roles else 'default'), roles)[0]


def pack_session(data):
    """Persist one policy binding; record a different actual native route only if needed."""
    cfg = dict(data['config'])
    binding = cfg.get('model_binding')
    if not binding:
        return data
    actual = {k: cfg[k] for k in FIELDS if k in cfg and cfg[k] is not None and k != 'executable'}
    preferred = {k: binding[k] for k in FIELDS if k != 'executable'
                 and binding.get(k) is not None and not (k == 'model' and binding[k] == 'default')}
    if data['harness'] != binding['harness'] or actual != preferred:
        cfg['native_model'] = actual
    else:
        cfg.pop('native_model', None)
    for key in (*FIELDS, 'preferred_harness', 'session_choice', 'channel_choice', 'inherited_model_choice', 'model_fallbacks'):
        if key != 'executable':
            cfg.pop(key, None)
    # Retain backend launch options (environment, login and binary), but do
    # not store a second copy of the active model under harnesses.<backend>.
    cfg['harnesses'] = {backend: {k: v for k, v in options.items() if k not in FIELDS or k == 'executable'}
                       if backend in (data['harness'], binding['harness']) else options
                       for backend, options in cfg.get('harnesses', {}).items()}
    return {**data, 'config': cfg}


def unpack_session(data):
    cfg = dict(data.get('config') or {})
    binding = cfg.get('model_binding')
    if not binding:
        return data
    actual = cfg.pop('native_model', None)
    if actual is None:
        actual = {k: binding[k] for k in FIELDS if binding.get(k) is not None and
                  not (k == 'model' and binding[k] == 'default')}
    route_fields = set(FIELDS) - {'executable'}
    for field in route_fields:
        cfg.pop(field, None)
    cfg.update(actual)
    harnesses = {k: dict(v) for k,v in cfg.get('harnesses', {}).items()}

    def restore(backend, projection):
        options = harnesses.setdefault(backend, {})
        for field in route_fields:
            options.pop(field, None)
        options.update(projection)

    if binding['harness'] != data['harness']:
        restore(binding['harness'], {k:binding[k] for k in FIELDS if binding.get(k) is not None
                                     and not (k == 'model' and binding[k] == 'default')})
    # The actual snapshot is authoritative even when both harnesses are the
    # same. In particular, being absent from it means no provider override.
    restore(data['harness'], actual)
    cfg['harnesses'] = harnesses
    cfg['preferred_harness'] = binding['harness']
    if 'fallbacks' in binding:
        cfg['model_fallbacks'] = binding['fallbacks']
    return {**data, 'config': cfg}
