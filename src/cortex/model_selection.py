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
from cortex_harness.agy_models import AGY_FAST_MODEL, AGY_REVIEW_MODEL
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


def baseline(base):
    cfg = base.config
    backend = cfg.get('preferred_harness', base.harness)
    route = dict(cfg.get('harnesses', {}).get(backend, {}))
    if backend == 'claude':
        route = {k: v for k, v in route.items() if k in ('model', 'effort', 'executable')}
    if backend == base.harness:
        for field in ('model', 'effort'):
            if cfg.get(field) is not None:
                route.setdefault(field, cfg[field])
    route['backend'] = backend
    return route



def default_choice(store, base, target):
    row = store.db.execute('SELECT choice FROM model_defaults WHERE platform=? AND channel=?',
                           (target.platform, target.channel)).fetchone()
    # A persisted NULL explicitly resets to inherited baseline, not the old file.
    chosen = json.loads(row['choice']) if row and row['choice'] is not None else None
    if row is None:
        chosen = base.config.get('channel_choice')
    if chosen is None:
        return base.config.get('inherited_model_choice') or baseline(base)
    if not isinstance(chosen, dict) or not chosen.get('backend') or not isinstance(chosen.get('model'), str):
        raise ValueError('invalid channel model choice')
    return dict(chosen)


def resolve_source_model_choice(store, base):
    """Resolve the live model choice bound to ``base``'s source channel/group or session."""
    cfg = base.config or {}
    session_choice = cfg.get('session_choice')
    if isinstance(session_choice, dict) and session_choice.get('backend') and isinstance(session_choice.get('model'), str):
        return dict(session_choice)
    target = base.target
    if target and target.platform and target.channel and not target.thread:
        row = store.db.execute(
            'SELECT choice FROM model_defaults WHERE platform=? AND channel=?',
            (target.platform, target.channel),
        ).fetchone()
        if row is not None:
            if row['choice'] is not None:
                chosen = json.loads(row['choice'])
                if not isinstance(chosen, dict) or not chosen.get('backend') or not isinstance(chosen.get('model'), str):
                    raise ValueError('invalid channel model choice')
                return dict(chosen)
            reset_choice = cfg.get('inherited_model_choice') or baseline(base)
            return dict(reset_choice) if isinstance(reset_choice, dict) and reset_choice.get('model') else None
    if base.harness != cfg.get('preferred_harness', base.harness):
        return None
    channel_choice = cfg.get('channel_choice')
    if isinstance(channel_choice, dict) and channel_choice.get('backend') and isinstance(channel_choice.get('model'), str):
        return dict(channel_choice)
    base_route = baseline(base)
    return dict(base_route) if base_route.get('model') else None



def apply_choice(session, route, *, bind=False):
    cfg = deepcopy(session.config)
    backend = route['backend']
    route_fields = ('model', 'effort', 'provider', 'context_window', 'max_tokens')
    for field in route_fields:
        cfg.pop(field, None)
    backend_cfg = cfg.setdefault('harnesses', {}).setdefault(backend, {})
    for field in route_fields:
        backend_cfg.pop(field, None)
    for field, value in backend_cfg.items():
        cfg[field] = value
    for field, value in route.items():
        if field in ('backend', 'display_name'):
            continue
        if field == 'executable':
            cfg[backend + '_executable'] = value
        else:
            cfg[field] = value
        backend_cfg[field] = value
    cfg['preferred_harness'] = backend
    if bind and route.get('model'):
        cfg['session_choice'] = {k: v for k, v in route.items() if k != 'display_name'}
    from cortex_harness.availability import reconcile_fallback_harnesses
    reconcile_fallback_harnesses(cfg, harness=backend, backend=backend, model=route.get('model'))
    native=session.native_session_id
    old_key = native_key(session.harness, session.config)
    cfg.pop('agy_account_id', None)
    new_key = native_key(backend, cfg)
    if new_key != old_key:
        if native:cfg.setdefault('native_sessions',{})[old_key]=native
        native=cfg.get('native_sessions',{}).get(new_key)
    return replace(session, harness=backend, native_session_id=native,config=cfg)


def qq_group_dialogue(session):
    """Only group-facing persistent QQ conversations, not isolated work scopes."""
    target = session.target
    if target.platform != 'qq' or any(session.config.get(key) for key in
            ('ephemeral', 'public', 'execution_scope', 'hidden_c2c', 'scheduled_isolated', 'observation')):
        return False
    root = 'qq:' + target.channel
    return session.session_id == (root + ':s:' + target.thread if target.thread else root)


def dialogue_choice(store, session):
    """Read the current binding, including when input was queued before the switch."""
    choice = session.config.get('session_choice')
    if choice or not qq_group_dialogue(session):
        return choice
    row = store.db.execute("SELECT choice FROM model_defaults WHERE platform='qq' AND channel=?",
                           (session.target.channel,)).fetchone()
    if row is not None:
        return json.loads(row[0]) if row[0] else session.config.get('inherited_model_choice')
    return session.config.get('channel_choice')


def sync_qq_dialogues(store, root, choice):
    """Called inside the group-default transaction, before its success receipt."""
    rows = store.db.execute(
        'SELECT session_id,default_mode FROM sessions WHERE session_id=? OR session_id GLOB ?',
        (root.session_id, root.session_id + ':s:*')).fetchall()
    for sid, mode in rows:
        original = session = store.session(sid)
        if not qq_group_dialogue(session):
            continue
        cfg = dict(session.config)
        if sid == root.session_id:
            # Older group commands stored an extra pin on the root.
            cfg.pop('session_choice', None)
        elif cfg.get('session_choice'):
            continue
        cfg.setdefault('inherited_model_choice', baseline(session))
        selected = choice or cfg['inherited_model_choice']
        active = store.active_turn(sid)
        cfg.pop('model_switch_after_turn', None)
        if active and (session.harness != selected['backend'] or any(
                session.config.get(key) != selected.get(key) for key in ('model', 'provider', 'effort'))):
            cfg['model_switch_after_turn'] = active['turn_id']
        session = replace(session, config=cfg)
        if not active:
            session = apply_choice(session, selected)
        if session != original:
            store.put_session(session, default_mode=mode)


def retired_choice_replacement(session):
    choice = session.config.get('session_choice') or baseline(session)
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


async def catalogs(session):
    """Read model/list and AGY models; never infer an allowed-model table."""
    cfg = session.config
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
                effort = cfg.get('harnesses', {}).get('codex', {}).get('effort', cfg.get('effort'))
                if supported and effort not in supported:
                    effort = value.get('defaultReasoningEffort')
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
        choices.update(codex_catalog_routes(cfg, environment(session), load_env_value_fn=load_env_value))
    except Exception as exc:
        notes.append('Custom Codex catalog unavailable: ' + type(exc).__name__)
    try:
        live, live_notes = await asyncio.to_thread(_fetch_dsh_models, session, choices)
        choices.update(live)
        notes.extend(live_notes)
    except Exception as exc:
        notes.append('DSH live catalog unavailable: ' + type(exc).__name__)
    for model in DSH_MODELS:
        choices.setdefault(model, {'backend': 'dsh', 'model': model})
    claude = (claude_config(cfg) if session.harness == 'claude'
              else cfg.get('harnesses', {}).get('claude'))
    model = (claude.get('model') or 'default') if isinstance(claude, dict) else None
    if isinstance(model, str) and CLAUDE_MODEL_NAME.fullmatch(model):
        # A compatible endpoint can share a model name with another harness.
        choices['claude/' + model] = {'backend': 'claude', 'model': model}
    return choices, notes



async def read_catalog(session, injected):
    result = (injected or catalogs)(session)
    return await result if inspect.isawaitable(result) else result



def channel_base(store, session, target):
    # Slack threads carry the channel's configured baseline, independently of
    # any historical channel conversation or another thread's model choice.
    if session.target.platform=='slack' and session.config.get('inherited_model_choice'):
        return apply_choice(session,session.config['inherited_model_choice'])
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
MODEL_ALIASES = {
    # Retired subscription Flash/Argon shorthands move to their active defaults.
    '3.8f': AGY_FAST_MODEL,
    '4': AGY_REVIEW_MODEL,
    'orch': 'gemini-pro-orchestrator',
    'orchestrator': 'gemini-pro-orchestrator',
    'orch-c': 'gemini-pro-orchestrator',
    'orch-carbon': 'gemini-pro-orchestrator',
    'orchestrator-carbon': 'gemini-pro-orchestrator',
    'orch-a': 'gemini-pro-orchestrator-argon',
    'orch-argon': 'gemini-pro-orchestrator-argon',
    'orchestrator-argon': 'gemini-pro-orchestrator-argon',
}
SUPPORTED_HARNESSES = ('codex', 'agy', 'dsh', 'claude')
DSH_MODELS = ('deepseek-flash', 'deepseek-v4-pro', 'deepseek-chat', 'deepseek-reasoner')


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
    if harness == 'agy':
        route.setdefault('model', default_agy_model(cfg))
        route.setdefault('executable', cfg.get('agy_executable', paths.resolve_agy_executable()))
    elif harness == 'dsh':
        route.setdefault('model', 'deepseek-flash')
    elif harness == 'codex':
        route.setdefault('model', (cfg.get('model') if session.harness == 'codex' else None) or 'gpt-6.1-sol')
    elif harness == 'claude':
        route.setdefault('model', 'default')  # Claude CLI resolves its native default.
    route['backend'] = harness
    return route


def _configured_choices(store, session, target):
    cfg = session.config
    executable = cfg.get('agy_executable', paths.resolve_agy_executable())
    known = {}
    for canonical in MODEL_ALIASES.values():
        known[canonical] = {'backend': 'agy', 'model': canonical, 'executable': executable}
    for dsh_model in DSH_MODELS:
        known[dsh_model] = {'backend': 'dsh', 'model': dsh_model}
    for b_name, b_cfg in (cfg.get('harnesses') or {}).items():
        if b_name in SUPPORTED_HARNESSES and isinstance(b_cfg, dict) and isinstance(b_cfg.get('model'), str):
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
    if isinstance(current, dict) and current.get('backend') in SUPPORTED_HARNESSES and isinstance(current.get('model'), str):
        entry = dict(current)
        if entry['backend'] == 'agy':
            entry.setdefault('executable', executable)
        known[entry['model']] = entry
    return known


async def resolve_spawn_choice(store, session, *, target=None, model=None, harness=None, catalog=None):
    harness = harness.strip().lower() if isinstance(harness, str) and harness.strip() else None
    model = model.strip() if isinstance(model, str) and model.strip() else None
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
    if catalog is None:
        fast = _configured_choices(store, session, target)
        token = MODEL_ALIASES.get(model.lower(), model).lower()
        exact = [name for name in fast if name.lower() == token]
        if len(exact) == 1:
            chosen = dict(fast[exact[0]])
            if harness and chosen.get('backend') != harness:
                raise ValueError('model_backend_mismatch')
            return chosen
    choices, _notes = await read_catalog(session, catalog)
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
    if name == 'deepseek-flash':
        forms.insert(0, 'dsh')
    elif name == 'gemini-pro-orchestrator':
        forms = ['orch', 'orchestrator', 'orch-c', 'orch-carbon', 'orchestrator-carbon', *forms]
    elif name == 'gemini-pro-orchestrator-argon':
        forms = ['orch-a', 'orch-argon', 'orchestrator-argon', *forms]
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
    return list(dict.fromkeys(forms))


def model_matches(requested, choices):
    """Exact ID, established alias, derived alias, then unique-name prefixes.

    Return all candidates on ambiguity; callers never choose one arbitrarily.
    Only canonical IDs present in the supplied live catalog can be returned.
    """
    token = requested.lower()
    exact = [name for name in choices if name.lower() == token]
    if exact:
        return exact
    if token in MODEL_ALIASES:
        pinned = [name for name in choices if name.lower() == MODEL_ALIASES[token]]
        return pinned if pinned else [name for name in choices if token in _forms(name)]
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
    provider = route.get('provider') if isinstance(route, dict) else None
    if provider and name.startswith(provider + '/'):
        return [provider + '/' + alias for alias in _forms(name.split('/', 1)[1])]
    return _forms(name)


def model_shorthands(choices):
    """Only advertise aliases that resolve back to exactly this model."""
    return {name: [alias for alias in _route_forms(name, choices[name])
                   if alias not in ('list', 'reset') and alias != name.lower()
                   and model_matches(alias, choices) == [name]]
            for name in choices}
