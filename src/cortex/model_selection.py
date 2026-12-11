"""Shared model catalogs, alias matching and model-choice inheritance."""
from __future__ import annotations
from cortex import paths
import asyncio
from copy import deepcopy
from dataclasses import replace
import inspect
import json
import re
from .contracts import CortexError,Target
from cortex_harness.availability import default_agy_model
from cortex_harness.app_server import AsyncJsonlAppServer
from cortex_harness.common import environment, load_env_value, native_key
from cortex_harness.claude_config import claude_config
from cortex_harness.dsh_provider import (
    DEFAULT_DSH_PROVIDER,
    configured_base_url,
    configured_key_file,
)
from cortex_harness.custom_provider import base_url as custom_base_url, codex_catalog_routes, definition, upstream_model_id
from cortex_harness.dsh_provider import providers
MODEL_NAME=re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]*')
CLAUDE_MODEL_NAME = re.compile(MODEL_NAME.pattern + r'(?:\[1m\])?')


from .model_roles import as_choice, choice_spec, make_binding, resolve_effective_model, role_spec


def legacy_binding(session):
    cfg = session.config
    preset = cfg.get('session_choice')
    if cfg.get('model_binding') and not preset:
        return cfg['model_binding']
    backend = cfg.get('preferred_harness') or session.harness
    choice = None
    if isinstance(preset, dict) and preset.get('backend') and preset.get('model'):
        choice = preset
    else:
        route = dict((cfg.get('harnesses') or {}).get(backend) or {})
        if backend == session.harness:
            route.update({k: cfg[k] for k in ('model', 'effort', 'provider', 'context_window', 'max_tokens')
                          if cfg.get(k) is not None})
        choice = {**route, 'backend': backend}
    return make_binding(choice_spec({**choice, 'model': choice.get('model') or 'default'}),
                        'explicit' if preset else 'session:legacy', pinned=bool(preset))


def baseline(base):
    binding = legacy_binding(base)
    return as_choice(choice_spec(binding), binding.get('source', 'session'), binding.get('role'))


def _routes(store):
    table = getattr(store, 'event_route_table', None)
    return table if callable(getattr(table, 'model', None)) else None


def default_choice(store, base, target):
    table = _routes(store)
    if table:
        data = table.data
        choice = table.model(target.platform, target.channel)
        if data['schema_version'] == 3 or choice[1] != 'model_roles:default':
            return as_choice(*choice)
    # An old durable row can still carry the accepted inherited choice.
    # It is read-only compatibility, never projected onto a new session.
    inherited = base.config.get('inherited_model_choice')
    if isinstance(inherited, dict) and inherited.get('backend') and inherited.get('model'):
        return {**inherited, 'source': 'session:legacy'}
    return baseline(base)


def resolve_source_model_choice(store, base):
    """A live conversation takes its binding; a provisioning template takes the route."""
    if base.config.get('channel_template') or (not base.target.thread and not base.config.get('model_binding') and not base.config.get('session_choice')):
        if _routes(store) is not None or base.config.get('channel_template'):
            return default_choice(store, base, base.target)
        if base.harness != base.config.get('preferred_harness', base.harness):
            return {'backend':base.harness, **{k:base.config[k] for k in ('model','effort','provider') if base.config.get(k)}}
        return baseline(base)
    return dialogue_choice(store, base)


def bind_choice(session, route, *, pinned=False):
    cfg = deepcopy(session.config)
    cfg['model_binding'] = make_binding(choice_spec(route), route.get('source') or
                                        ('explicit' if pinned else 'session'), route.get('role'), pinned=pinned)
    for key in ('session_choice', 'channel_choice', 'inherited_model_choice', 'model_switch_after_turn'):
        cfg.pop(key, None)
    return replace(session, config=cfg)


def apply_choice(session, route, *, bind=False):
    cfg = deepcopy((bind_choice(session, route, pinned=True) if bind else session).config)
    backend = route['backend']
    route_fields = ('model', 'effort', 'provider', 'context_window', 'max_tokens')
    for field in route_fields:
        cfg.pop(field, None)
    previous_backend_cfg = (cfg.get('harnesses') or {}).get(session.harness, {})
    if backend != session.harness:
        for field in ('environment', 'agy_home'):
            if field in previous_backend_cfg:
                cfg.pop(field, None)
    backend_cfg = cfg.setdefault('harnesses', {}).setdefault(backend, {})
    for field in route_fields:
        backend_cfg.pop(field, None)
    for field, value in backend_cfg.items():
        cfg[field] = value
    for field, value in route.items():
        if field in ('backend', 'display_name', 'source', 'role', 'pinned', 'fallbacks', 'no_fallback'):
            continue
        if field == 'model' and value == 'default':
            continue
        if field == 'executable':
            cfg[backend + '_executable'] = value
        else:
            cfg[field] = value
        backend_cfg[field] = value
    cfg['preferred_harness'] = backend
    cfg.pop('model_fallbacks', None)
    if 'fallbacks' in route:
        cfg['model_fallbacks'] = route['fallbacks']
    from cortex_harness.availability import reconcile_fallback_harnesses
    reconcile_fallback_harnesses(cfg, harness=backend, backend=backend, model=route.get('model'),
                                 explicit_disable=route.get('no_fallback') or route.get('fallbacks') == [])
    native=session.native_session_id
    old_key = native_key(session.harness, session.config)
    if backend != session.harness or cfg.get('provider') != session.config.get('provider'):
        cfg.pop('agy_account_id', None)
    new_key = native_key(backend, cfg)
    if new_key != old_key:
        if native:cfg.setdefault('native_sessions',{})[old_key]=native
        native=cfg.get('native_sessions',{}).get(new_key)
    return replace(session, harness=backend, native_session_id=native,config=cfg)


def qq_group_dialogue(session):
    """Only group-facing persistent QQ conversations, not isolated work scopes."""
    target = session.target
    from .platform_registry import supports
    if not supports(target.platform, 'group_dialogue') or any(session.config.get(key) for key in
            ('ephemeral', 'public', 'execution_scope', 'hidden_c2c', 'scheduled_isolated', 'observation')):
        return False
    root = target.platform + ':' + target.channel
    return session.session_id == (root + ':s:' + target.thread if target.thread else root)


def dialogue_choice(store, session):
    binding = legacy_binding(session)
    table = _routes(store)
    if table:
        spec, _, role = table.model(session.target.platform, session.target.channel, binding=binding)
        return as_choice(spec, 'session', role)
    return baseline(session)


def refresh_model(store, session, *, new=False, override=None, reset=False):
    choice = override or (default_choice(store, session, session.target) if new or reset else dialogue_choice(store, session))
    pinned = bool(override) or (not new and not reset and legacy_binding(session).get('pinned', False))
    if not new and not reset and not override:
        choice = {**choice, 'source': legacy_binding(session)['source']}
    changed = bind_choice(session, choice, pinned=pinned)
    if store.active_turn(session.session_id):
        return changed
    if not (new or reset or override):
        old = legacy_binding(session)
        if choice_spec(choice) == choice_spec(old) and not session.config.get('session_choice'):
            # A presentation refresh never rewrites the actual native route
            # adopted by a completed fallback.
            return changed
    return apply_choice(changed, choice)


def retired_choice_replacement(session):
    choice = baseline(session)
    name = choice.get('provider')
    if choice.get('backend') != 'dsh':
        return None
    entry = definition(name, session.config) or {}
    model = (entry.get('retired_models') or {}).get(upstream_model_id(choice.get('model'), name))
    if not model:
        return None
    capacity = (entry.get('model_capacities') or {}).get(model) or {}
    return {**choice, 'model': model, 'context_window': capacity.get('context_window'),
            'max_tokens': capacity.get('max_tokens')}


def repair_retired_choice(store, session):
    """Migrate on execution, atomically with respect to newer model controls."""
    with store.tx():
        live = store.session(session.session_id)
        replacement = retired_choice_replacement(live)
        if not replacement:
            return live
        updated = apply_choice(live, replacement, bind=True)
        mode = store.db.execute('SELECT default_mode FROM sessions WHERE session_id=?',
                                (session.session_id,)).fetchone()[0]
        store.put_session(updated, default_mode=mode)
        return updated


def _codex_role_effort(session, store):
    table = _routes(store)
    role = role_spec(table.data if table is not None else session.config, 'default')
    return role.get('effort') if role['harness'] == 'codex' else None


async def catalogs(session, *, store=None):
    """Read model/list and AGY models; never infer an allowed-model table."""
    cfg = session.config
    explicit_effort = (cfg.get('harnesses') or {}).get('codex', {}).get('effort')
    if not explicit_effort and session.harness == 'codex':
        explicit_effort = cfg.get('effort')
    inherited_effort = _codex_role_effort(session, store) if not explicit_effort else None
    choices, notes = {}, []
    server = AsyncJsonlAppServer([cfg.get('codex_executable', paths.resolve_codex_executable()), 'app-server'],
                                 cwd=session.workspace, env=environment(session))
    try:
        await server.start()
        await server.initialize()
        cursor = None
        while True:
            response = await server.request('model/list', {'cursor': cursor, 'limit': 100}, timeout=30)
            for value in response.get('data', []):
                model = value.get('model') or value.get('id')
                if not isinstance(model, str) or MODEL_NAME.fullmatch(model) is None:
                    continue
                route = {'backend': 'codex', 'model': model}
                supported = [r.get('reasoningEffort') if isinstance(r, dict) else r
                             for r in value.get('supportedReasoningEfforts', [])]
                effort = explicit_effort if not supported or explicit_effort in supported else None
                if not effort:
                    effort = (inherited_effort if inherited_effort and inherited_effort in supported
                              else value.get('defaultReasoningEffort'))
                if effort:
                    route['effort'] = effort
                choices[model] = route
            cursor = response.get('nextCursor')
            if not cursor:
                break
    except Exception as exc:
        notes.append('Codex catalog unavailable: ' + type(exc).__name__)
    finally:
        await server.close()
    executable = cfg.get('agy_executable', paths.resolve_agy_executable())
    try:
        process = await asyncio.create_subprocess_exec(executable, 'models', stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL, env=environment(session))
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 30)
        except BaseException:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        if process.returncode:
            raise RuntimeError('AGY model directory failed')
        count = 0
        for line in stdout.decode().splitlines():
            model, separator, _ = line.partition('\t')
            if separator and MODEL_NAME.fullmatch(model):
                choices[model] = {'backend': 'agy', 'model': model, 'executable': executable}
                count += 1
        if not count:
            raise ValueError('empty AGY model directory')
    except Exception as exc:
        notes.append('AGY catalog unavailable: ' + type(exc).__name__)
    try:
        from cortex_harness.gemini_api import catalog as gemini_catalog
        choices.update(await asyncio.to_thread(gemini_catalog, cfg))
    except Exception as exc:
        notes.append('Gemini API catalog unavailable: ' + type(exc).__name__)
    try:
        choices.update(codex_catalog_routes(cfg, environment(session), load_env_value_fn=load_env_value,
                                            effort=explicit_effort or inherited_effort))
    except Exception as exc:
        notes.append('Custom Codex catalog unavailable: ' + type(exc).__name__)
    try:
        live, live_notes = await asyncio.to_thread(_fetch_dsh_models, session, choices)
        choices.update(live)
        notes.extend(live_notes)
    except Exception as exc:
        notes.append('DSH live catalog unavailable: ' + type(exc).__name__)
    for model in DSH_MODELS:
        choices.setdefault(model, {'backend': 'dsh', 'model': model, 'catalog_static_fallback': True})
    claude = (claude_config(cfg) if session.harness == 'claude'
              else cfg.get('harnesses', {}).get('claude'))
    model = (claude.get('model') or 'default') if isinstance(claude, dict) else None
    if isinstance(model, str) and CLAUDE_MODEL_NAME.fullmatch(model):
        # A compatible endpoint can share a model name with another harness.
        choices['claude/' + model] = {'backend': 'claude', 'model': model}
    if not any(cfg.get(k) for k in ('public', 'semi_public', 'isolated_context')) and (
            'opencode' in (cfg.get('harnesses') or {}) or cfg.get('opencode_profile_dir') or session.harness == 'opencode'):
        from cortex_harness.opencode import catalog as opencode_catalog
        try:
            choices.update(await opencode_catalog(session))
        except Exception as exc:
            notes.append('OpenCode catalog unavailable: ' + type(exc).__name__)
    return choices, notes



async def read_catalog(session, injected, *, store=None):
    if injected is not None:
        result = injected(session)
    else:
        result = catalogs(session, store=store)
    choices, notes = await result if inspect.isawaitable(result) else result
    if any(session.config.get(k) for k in ('public', 'semi_public', 'isolated_context')):
        choices = {name: route for name, route in choices.items() if not isinstance(route, dict) or route.get('backend') != 'opencode'}
    return choices, notes



def channel_base(store, session, target):
    # Logical ancestry is authoritative when several sessions share an IM target.
    seen=set()
    while session.config.get('parent_session_id'):
        if session.session_id in seen:
            raise CortexError('session_parent_cycle',category='routing')
        seen.add(session.session_id)
        session=store.session(session.config['parent_session_id'])
    if session.target == Target(target.platform,target.channel) and not session.config.get('ephemeral'):
        return session
    roots = [s for s in store.route_sessions()
             if s.target == Target(target.platform, target.channel) and not s.config.get('ephemeral')]
    if len(roots) > 1:
        raise CortexError('session_route_not_unique', target.channel, category='routing')
    return roots[0] if roots else session






# Preserve established aliases even when a catalog is only partly read.
# Match the shorthand to the live catalog, not to a preinstalled model ID.
_SHORT_ALIAS_SHAPES = {
    '4': re.compile(r'gemini-(?:4)-hydrogen-medium'),
    '3.8f': re.compile(r'gemini-\d+(?:\.\d+)*-neon-medium'),
}
from .harness_registry import names as harness_names

SUPPORTED_HARNESSES = harness_names()
from cortex_harness.dsh_provider import DEFAULT_DSH_MODEL
DSH_MODELS = (DEFAULT_DSH_MODEL, 'deepseek-chat', 'deepseek-reasoner')


def dsh_catalog():
    return {model: {'backend': 'dsh', 'model': model} for model in DSH_MODELS}


def _positive_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _catalog_item_allowed(spec, item):
    if spec.name == DEFAULT_DSH_PROVIDER:
        return True
    if spec.custom is not None:
        model = item.get('id')
        return (isinstance(model, str) and model not in spec.custom.get('excluded_models', ())
                and not model.startswith(tuple(spec.custom.get('excluded_model_prefixes', ()))))
    if item.get('status') not in (None, 'Published'):
        return False
    task_types = item.get('task_type')
    if task_types and not any(str(value).lower() in {'text_generation', 'textgeneration'}
                             for value in task_types):
        return False
    features = item.get('features') if isinstance(item.get('features'), dict) else {}
    tools = features.get('tools') if isinstance(features.get('tools'), dict) else {}
    return tools.get('function_calling') is True


def _build_dsh_route(spec, item):
    model = item.get('id')
    if not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
        return None
    route = {'backend': 'dsh', 'model': model}
    if spec.name != DEFAULT_DSH_PROVIDER:
        route['provider'] = spec.name
    disp = item.get('name')
    if isinstance(disp, str) and disp.strip() and disp.strip().lower() != model.lower():
        route['display_name'] = disp.strip()
    limits = item.get('token_limits') if isinstance(item.get('token_limits'), dict) else {}
    context_window = _positive_int(limits.get('context_window'))
    max_tokens = _positive_int(limits.get('max_output_token_length'))
    known = ((spec.custom or {}).get('model_capacities') or {}).get(model) or {}
    context_window = context_window or _positive_int(known.get('context_window'))
    max_tokens = max_tokens or _positive_int(known.get('max_tokens'))
    if context_window:
        route['context_window'] = context_window
    if max_tokens:
        route['max_tokens'] = max_tokens
    return route


def fetch_provider_model_items(cfg, env, spec, *, timeout=10):
    import urllib.request
    key_file = configured_key_file(spec, cfg) or spec.default_key_file
    api_key = env.get(spec.api_key_env)
    if not api_key:
        api_key = load_env_value(key_file, spec.api_key_env)
    if not api_key:
        raise RuntimeError(f'missing {spec.api_key_env}')
    file_url = load_env_value(key_file, spec.base_url_env) if spec.base_url_env else None
    explicit = configured_base_url(spec, cfg)
    if spec.custom is not None:
        url = env.get(spec.base_url_env) or spec.default_base_url or file_url
        base_url = custom_base_url(url or '')
    else:
        base_url = (env.get(spec.base_url_env) or explicit or file_url or spec.default_base_url).rstrip('/')
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if (spec.custom or {}).get('direct_no_proxy') else urllib.request.build_opener())
    req = urllib.request.Request(f'{base_url}/models', headers={
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'User-Agent': 'cortex-model-catalog/1.0',
    })
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode('utf-8'))
    items = payload.get('data')
    if not isinstance(items, list):
        raise ValueError('invalid model directory')
    return items


def _provider_models(session, spec):
    items = fetch_provider_model_items(session.config, environment(session), spec)
    discovered = {}
    for item in items:
        if not isinstance(item, dict) or not _catalog_item_allowed(spec, item):
            continue
        route = _build_dsh_route(spec, item)
        if route is not None:
            discovered[route['model']] = route
    if not discovered:
        raise ValueError('empty DSH model directory')
    return discovered


def _fetch_dsh_models(session, existing_choices=None):
    discovered, notes = {}, []
    reserved = dict(existing_choices or {})
    for spec in providers(session.config):
        try:
            models = _provider_models(session, spec)
        except Exception as exc:
            notes.append(f'DSH {spec.display_name} catalog unavailable: {type(exc).__name__}')
            continue
        for model, route in models.items():
            occupied = {key.lower() for key in (*reserved, *discovered)}
            prefixes = tuple((spec.custom or {}).get('qualified_model_prefixes', ()))
            if spec.custom is not None and (model.lower() in occupied or model.lower().startswith(prefixes)):
                qualified = f'{spec.name}/{model}'
                if qualified.lower() not in occupied:
                    discovered[qualified] = {**route, 'model': qualified}
                continue
            if model in discovered or model in reserved:
                kept = (discovered.get(model) or reserved.get(model) or {}).get('provider', DEFAULT_DSH_PROVIDER)
                notes.append(f'DSH model {model} appears under multiple providers; kept {kept}')
                continue
            discovered[model] = route
    if not discovered:
        raise RuntimeError('no DSH provider catalog available')
    return discovered, notes


def _match_dsh_model(token):
    matches = model_matches(token, dsh_catalog())
    return matches[0] if len(matches) == 1 else None


def route_backend_label(route):
    """Render the backend plus a non-default provider, if any."""
    backend = str(route.get('backend') or '')
    provider_name = route.get('provider')
    if provider_name and provider_name != DEFAULT_DSH_PROVIDER:
        return f'{backend}/{provider_name}'
    return backend


def is_direct_dsh_choice(value):
    if isinstance(value, dict):
        return (value.get('backend') == 'dsh'
                and value.get('provider') in (None, DEFAULT_DSH_PROVIDER)
                and isinstance(value.get('model'), str)
                and _match_dsh_model(value['model']) is not None)
    if not isinstance(value, str) or not value.strip():
        return False
    req_harness, req_model = None, value.strip()
    for sep in ('/', ':'):
        prefix, found, rest = req_model.partition(sep)
        if found and prefix.lower() in SUPPORTED_HARNESSES and rest.strip():
            req_harness, req_model = prefix.lower(), rest.strip()
            break
    if req_harness not in (None, 'dsh'):
        return False
    if req_harness is None and req_model.lower() == 'dsh':
        return True
    return _match_dsh_model(req_model) is not None


def is_direct_claude_choice(value):
    if isinstance(value, dict):
        return value.get('backend') == 'claude'
    if not isinstance(value, str):
        return False
    value = value.strip().lower()
    return value == 'claude' or value.startswith(('claude/', 'claude:'))


def default_harness_choice(store, session, target, harness):
    harness = 'opencode' if harness.lower() == 'oc' else harness.lower()
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError('invalid_harness')
    current = default_choice(store, session, target or session.target)
    if current.get('backend') == harness and current.get('model'):
        route = dict(current)
        if harness == 'agy':
            route.setdefault('executable', session.config.get('agy_executable', paths.resolve_agy_executable()))
        return route
    cfg = session.config
    route = {k: v for k, v in dict(cfg.get('harnesses', {}).get(harness, {})).items()
             if k in ('model', 'effort', 'executable', 'provider', 'context_window', 'max_tokens')}
    if harness == session.harness:
        for field in ('model', 'effort'):
            if cfg.get(field) is not None:
                route.setdefault(field, cfg[field])
    table = _routes(store)
    if table:
        for role in ('default', 'worker', 'fast', 'distill', 'review'):
            option = role_spec(table.data, role)
            if option['harness'] == harness:
                for key in ('model', 'effort', 'provider', 'executable'):
                    if option.get(key) is not None:
                        route.setdefault(key, option[key])
                break
    if harness == 'agy':
        route.setdefault('model', default_agy_model(cfg) or 'default')
        route.setdefault('executable', cfg.get('agy_executable', paths.resolve_agy_executable()))
    elif harness == 'dsh':
        route.setdefault('model', 'deepseek-flash')
    elif harness == 'codex':
        route.setdefault('model', (cfg.get('model') if session.harness == 'codex' else None) or 'default')
    elif harness == 'claude':
        route.setdefault('model', 'default')  # Claude CLI resolves its native default.
    if harness == 'opencode' and not route.get('model'):
        raise ValueError('model_unavailable')
    route.setdefault('model', 'default')
    route['backend'] = harness
    return route


def _configured_choices(store, session, target):
    cfg = session.config
    executable = cfg.get('agy_executable', paths.resolve_agy_executable())
    known = {}
    for dsh_model in DSH_MODELS:
        known[dsh_model] = {'backend': 'dsh', 'model': dsh_model}
    for b_name, b_cfg in (cfg.get('harnesses') or {}).items():
        if b_name in SUPPORTED_HARNESSES and b_name != 'opencode' and isinstance(b_cfg, dict) and isinstance(b_cfg.get('model'), str):
            entry = {k: v for k, v in b_cfg.items()
                     if k in ('model', 'effort', 'executable', 'provider', 'context_window', 'max_tokens')}
            entry['backend'] = b_name
            if b_name == 'agy':
                entry.setdefault('executable', executable)
            known[b_cfg['model']] = entry
    try:
        current = default_choice(store, session, target or session.target)
    except Exception:
        current = None
    if isinstance(current, dict) and current.get('backend') in SUPPORTED_HARNESSES and current.get('backend') != 'opencode' and isinstance(current.get('model'), str):
        entry = dict(current)
        if entry['backend'] == 'agy':
            entry.setdefault('executable', executable)
        known[entry['model']] = entry
    return known


async def resolve_spawn_choice(store, session, *, target=None, model=None, harness=None, catalog=None):
    harness = harness.strip().lower() if isinstance(harness, str) and harness.strip() else None
    harness = 'opencode' if harness == 'oc' else harness
    model = model.strip() if isinstance(model, str) and model.strip() else None
    oc = re.match(r'^(?:oc|opencode)(?:[/:](.*))?$', model or '', re.I)
    if oc or (harness == 'opencode' and not (model or '').startswith('role:')):
        if harness and harness != 'opencode':
            raise ValueError('model_backend_mismatch')
        if any(session.config.get(k) for k in ('public', 'semi_public', 'isolated_context')):
            raise ValueError('model_unavailable')
        token = oc[1] if oc else model
        if not token:
            configured = default_harness_choice(store, session, target, 'opencode')
            token = configured['model']
            if configured.get('provider'):
                token = configured['provider'] + '/' + token
            choices, _ = await read_catalog(session, catalog, store=store)
            choice = opencode_choice(token, choices)
            if configured.get('effort'):
                if configured['effort'] not in choice.get('opencode_variants', ()):
                    raise ValueError('unsupported_effort')
                choice['effort'] = configured['effort']
            return choice
        choices, _ = await read_catalog(session, catalog, store=store)
        return opencode_choice(token, choices)
    if model and model.startswith('role:'):
        from .model_roles import DEFAULT_ROLES, normalize_spec, resolve_spec
        table = _routes(store)
        roles = table.data['model_roles'] if table else DEFAULT_ROLES
        spec, role = resolve_spec(normalize_spec(model), roles)
        if harness and harness != spec['harness']:
            raise ValueError('model_backend_mismatch')
        if spec['harness'] == 'opencode':
            token = spec['model']
            if spec.get('provider'):
                token = spec['provider'] + '/' + token
            selected = await resolve_spawn_choice(store, session, target=target, model=token,
                                                  harness='opencode', catalog=catalog)
            if spec.get('effort'):
                if spec['effort'] not in selected.get('opencode_variants', ()):
                    raise ValueError('unsupported_effort')
                selected['effort'] = spec['effort']
            return {**as_choice(spec, 'explicit', role), **selected}
        return as_choice(spec, 'explicit', role)
    if model:
        for sep in ('/', ':'):
            prefix, found, rest = model.partition(sep)
            if found and prefix.lower() in SUPPORTED_HARNESSES and rest.strip():
                if harness and harness != prefix.lower():
                    raise ValueError('model_backend_mismatch')
                harness = prefix.lower()
                model = rest.strip()
                break
        if harness is None and model.lower() in SUPPORTED_HARNESSES:
            harness, model = model.lower(), None
    if harness is not None and harness not in SUPPORTED_HARNESSES:
        raise ValueError('invalid_harness')
    if harness == 'claude' and model is not None:
        if not CLAUDE_MODEL_NAME.fullmatch(model):
            raise ValueError('invalid_model_name')
        return {**default_harness_choice(store, session, target, harness), 'model': model}
    if model is not None and MODEL_NAME.fullmatch(model) is None:
        raise ValueError('invalid_model_name')
    if model is None and harness is None:
        return None
    if model is None:
        return default_harness_choice(store, session, target, harness)
    if harness in (None, 'dsh'):
        canonical = _match_dsh_model(model)
        if canonical is not None:
            return {'backend': 'dsh', 'model': canonical}
    configured_codex = None
    if catalog is None:
        fast = _configured_choices(store, session, target)
        exact = model_matches(model, fast) if model.lower() in _SHORT_ALIAS_SHAPES else [name for name in fast if name.lower() == model.lower()]
        if len(exact) == 1:
            chosen = dict(fast[exact[0]])
            if harness and chosen.get('backend') != harness:
                raise ValueError('model_backend_mismatch')
            if chosen.get('backend') != 'codex' or chosen.get('effort') or not _codex_role_effort(session, store):
                return chosen
            # A configured ID can be selected even during a catalog outage.
            # When present in the catalog, use its validated effort without
            # replacing the configured provider or launch options.
            configured_codex = (chosen, exact[0])
    choices, _notes = await read_catalog(session, catalog, store=store)
    if configured_codex is not None:
        chosen, name = configured_codex
        entry = choices.get(name, {})
        if entry.get('backend') == 'codex' and entry.get('provider') == chosen.get('provider') and entry.get('effort'):
            return {**chosen, 'effort': entry['effort']}
        return dict(chosen)
    pool = ({name: route for name, route in choices.items() if route.get('backend') == harness}
            if harness else choices)
    matches = model_matches(model, pool)
    if len(matches) == 1:
        return dict(pool[matches[0]])
    if len(matches) > 1:
        raise ValueError('model_ambiguous')
    if harness and model_matches(model, choices):
        raise ValueError('model_backend_mismatch')
    raise ValueError('model_unavailable')


EFFORT_ABBREVS = {
    'low': 'l',
    'medium': 'm',
    'high': 'h',
    'xhigh': 'xh',
}


def _forms(model):
    name = model.lower()
    short = re.sub(r'^(?:gpt|gemini|claude|deepseek)-', '', name)
    forms = [short] if short != name else []
    if name == DEFAULT_DSH_MODEL:
        forms.insert(0, 'dsh')
    elif re.fullmatch(r'gemini-pro-orchestrator(?:-argon)?', name):
        forms.extend(('orch-a', 'orch-argon', 'orchestrator-argon') if name.endswith('-argon')
                       else ('orch', 'orchestrator', 'orch-c', 'orch-carbon', 'orchestrator-carbon'))
    gpt_match = re.fullmatch(r'gpt-(\d+(?:\.\d+)*)-(.+)', name)
    if gpt_match:
        version, family = gpt_match.groups()
        compact_family = family.replace('-', '')
        family_abbr = ''.join(part[0] for part in family.split('-') if part)
        forms.extend([
            version + compact_family,
            version + family_abbr,
            short.rsplit('-', 1)[-1],
        ])
    elif re.match(r'^gpt-\d', name):
        forms.append(short.rsplit('-', 1)[-1])
    match = re.fullmatch(r'gemini-(\d+(?:\.\d+)*)-(.+)', name)
    if match:
        version, family = match.groups()
        billing = '-api' if family.endswith('-api') else ''
        if billing:
            family = family[:-len(billing)]
        candidate, _, suffix = family.rpartition('-')
        effort = suffix if suffix in EFFORT_ABBREVS else None
        if effort:
            family = candidate
        family_abbr = ''.join(part[0] for part in family.split('-') if part)
        stem = version + family_abbr
        forms.insert(0, stem + (EFFORT_ABBREVS[effort] if effort else '') + billing)
        if effort == 'medium':
            forms.insert(0, stem + billing)
    if name == 'gemini-flash-lite-latest':
        forms.extend(('fl-latest', 'fll'))
    forms.extend(key for key, shape in _SHORT_ALIAS_SHAPES.items() if shape.fullmatch(name))
    return list(dict.fromkeys(forms))


def model_matches(requested, choices):
    """Exact ID, established alias, derived alias, then unique-name prefixes.

    Return all candidates on ambiguity; callers never choose one arbitrarily.
    Only canonical IDs present in the supplied live catalog can be returned.
    """
    token = requested.lower()
    oc = re.match(r'^(?:oc|opencode)[/:](.+)$', token)
    if oc:
        return _opencode_matches(oc[1], choices)[0]
    if isinstance(choices, dict):
        choices = {name: route for name, route in choices.items() if not isinstance(route, dict) or route.get('backend') != 'opencode'}
    exact = [name for name in choices if name.lower() == token]
    if exact:
        return exact
    if token in _SHORT_ALIAS_SHAPES:
        return [name for name in choices if _SHORT_ALIAS_SHAPES[token].fullmatch(name.lower())]
    aliases = [name for name in choices if token in _forms(name)]
    if aliases:
        return aliases
    if '/' in token:
        qualifier, sub = token.split('/', 1)
        scoped = {}
        for name, route in choices.items():
            if isinstance(route, dict) and str(route.get('provider', '')).lower() == qualifier:
                bare = name.split('/', 1)[1] if name.lower().startswith(qualifier + '/') else name
                scoped.setdefault(bare, []).append(name)
        if sub and scoped:
            return [name for bare in model_matches(sub, scoped) for name in scoped[bare]]
    return [name for name in choices if any(value.startswith(token)
            for value in [name.lower(), re.sub(r'^(?:gpt|gemini|claude|deepseek)-', '', name.lower())])]


def _route_forms(name, route):
    if isinstance(route, dict) and route.get('backend') == 'opencode':
        prefix = name[:-len(route['model'])]
        return [prefix + alias for alias in _forms(route['model'])]
    provider = route.get('provider') if isinstance(route, dict) else None
    if provider and name.startswith(provider + '/'):
        return [provider + '/' + alias for alias in _forms(name.split('/', 1)[1])]
    return _forms(name)


def _opencode_matches(token, choices):
    pool = {name: route for name, route in choices.items() if route.get('backend') == 'opencode'}
    qualifier = None
    if '/' in token:
        first, rest = token.split('/', 1)
        if any(str(route.get('provider', '')).lower() == first.lower() for route in pool.values()):
            qualifier, token = first, rest
            pool = {name: route for name, route in pool.items() if str(route.get('provider', '')).lower() == qualifier.lower()}
    by_model = {}
    for name, route in pool.items():
        by_model.setdefault(route['model'], []).append(name)
    matches = model_matches(token, list(by_model))
    effort = None
    if not matches:
        for value, short in EFFORT_ABBREVS.items():
            for suffix in ('-' + value, short):
                if token.lower().endswith(suffix) and len(token) > len(suffix):
                    candidates = model_matches(token[:-len(suffix)], list(by_model))
                    if candidates:
                        matches, effort = candidates, value
                        break
            if matches:
                break
    return [name for model in matches for name in by_model[model]], effort


def opencode_selector(route):
    # A persisted route may outlive the catalog that established uniqueness.
    return route.get('selector') or '/'.join(filter(None, ('oc', route.get('provider'), route.get('model'))))


def opencode_choice(token, choices):
    matches, effort = _opencode_matches(token, choices)
    if len(matches) != 1:
        raise ValueError('model_ambiguous' if matches else 'model_unavailable')
    route = dict(choices[matches[0]])
    if effort:
        if effort not in route.get('opencode_variants', ()):
            raise ValueError('unsupported_effort')
        route['effort'] = effort
    return route


def model_shorthands(choices):
    """Only advertise aliases that resolve back to exactly this model."""
    return {name: [alias for alias in _route_forms(name, choices[name])
                   if alias not in ('list', 'reset') and alias != name.lower()
                   and model_matches(alias, choices) == [name]]
            for name in choices}
