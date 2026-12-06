"""Deployment-defined OpenAI-compatible providers and Codex app-server routing."""
from __future__ import annotations

from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
from urllib.parse import urlparse

from cortex import paths

_NAME = re.compile(r'[a-z0-9][a-z0-9_-]*')
_ENV = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def definitions(cfg=None):
    """Read a private registry file, with per-install/session JSON overrides."""
    value = {}
    explicit = os.environ.get('CORTEX_CUSTOM_PROVIDERS_FILE')
    path = Path(explicit).expanduser() if explicit else paths.config_dir() / 'custom-providers.json'
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if explicit:
            raise
    if not isinstance(value, dict):
        raise ValueError('custom provider registry must be a JSON object')
    return {**value, **((cfg or {}).get('custom_providers') or {})}


def definition(name, cfg=None):
    if not name or name in {'openai', 'codex', 'deepseek-official', 'volcengine-ark'}:
        return None
    entry = definitions(cfg).get(name)
    if entry is None:
        return None
    if not _NAME.fullmatch(name) or not isinstance(entry, dict):
        raise ValueError('invalid custom provider definition')
    return entry


def wire_apis(entry):
    value = entry.get('wire_api', 'openai-completions')
    return value if isinstance(value, list) else [value]


def env_names(entry):
    key = entry.get('api_key_env')
    url = entry.get('base_url_env')
    if not isinstance(key, str) or not _ENV.fullmatch(key) or (
            url is not None and (not isinstance(url, str) or not _ENV.fullmatch(url))):
        raise ValueError('custom provider requires a valid api_key_env and optional base_url_env')
    return key, url


def base_url(value):
    parsed = urlparse(value)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError('custom provider requires an HTTP(S) base_url without credentials, query or fragment')
    return value.rstrip('/')


def upstream_model_id(model, provider_name=None):
    """Remove only the selected provider's explicit prefix, not vendor model slashes."""
    raw = str(model or '')
    return raw.removeprefix(f'{provider_name}/') if provider_name else raw


def codex_route_provider(cfg):
    cfg = cfg or {}
    return cfg.get('provider') or ((cfg.get('harnesses') or {}).get('codex') or {}).get('provider')


def ensure_direct_no_proxy(env, url):
    host = urlparse(url).hostname
    if not host:
        return
    items = [item.strip() for key in ('NO_PROXY', 'no_proxy')
             for item in env.get(key, '').split(',') if item.strip()]
    env['NO_PROXY'] = env['no_proxy'] = ','.join(dict.fromkeys([*items, '127.0.0.1', 'localhost', '::1', host]))


def resolve_credentials(entry, env, load_env_value):
    key_env, url_env = env_names(entry)
    file = entry.get('api_key_file')
    key = env.get(key_env) or (load_env_value(file, key_env) if file else None)
    url = ((env.get(url_env) if url_env else None) or entry.get('base_url') or
           (load_env_value(file, url_env) if file and url_env else None))
    return key_env, key, url


def codex_custom_overrides(cfg, env):
    name = codex_route_provider(cfg)
    entry = definition(name, cfg)
    if entry is None:
        return {}
    if 'responses' not in wire_apis(entry):
        raise ValueError(f'Codex provider {name} requires the responses wire API')
    from .common import load_env_value
    key_env, _, url = resolve_credentials(entry, env, load_env_value)
    prefix = f'model_providers.{name}.'
    overrides = {
        'model_provider': name,
        prefix + 'name': entry.get('display_name') or name,
        prefix + 'base_url': base_url(url or ''),
        prefix + 'wire_api': 'responses',
        prefix + 'env_key': key_env,
        prefix + 'requires_openai_auth': False,
        prefix + 'supports_websockets': False,
        'features.apps': False,
    }
    if model := cfg.get('model'):
        overrides['model'] = upstream_model_id(model, name)
    return overrides


def codex_launch_command(cfg, env):
    prefix = list(cfg.get('codex_prefix') or [cfg.get('codex_executable', paths.resolve_codex_executable())])
    overrides = {**codex_custom_overrides(cfg, env), **dict(cfg.get('codex_overrides') or {})}
    flags = [arg for key, value in overrides.items() for arg in ('-c', key + '=' + json.dumps(value))]
    return [*prefix, *flags, 'app-server', *(cfg.get('codex_raw_args') or ())]


def codex_catalog_routes(cfg, env, *, load_env_value_fn):
    routes = {}
    effort = ((cfg.get('harnesses') or {}).get('codex') or {}).get('effort', cfg.get('effort'))
    for name in definitions(cfg):
        entry = definition(name, cfg)
        if not entry or 'responses' not in wire_apis(entry):
            continue
        _, key, url = resolve_credentials(entry, env, load_env_value_fn)
        if not key or not url:
            continue
        for upstream, default_effort in (entry.get('codex_models') or {}).items():
            route_id = f'{name}/{upstream}'
            routes[route_id] = dict(backend='codex', provider=name, model=route_id, effort=effort or default_effort)
    return routes


def cleartext_diagnostics(cfg, env):
    from .common import load_env_value
    for name in definitions(cfg):
        entry = definition(name, cfg)
        if entry is None:
            continue
        _, key, url = resolve_credentials(entry, env, load_env_value)
        if not key or not url:
            continue
        endpoint = urlparse(base_url(url))
        host = endpoint.hostname
        try:
            loopback = ip_address(host).is_loopback
        except ValueError:
            loopback = host.rstrip('.').lower() == 'localhost'
        if endpoint.scheme == 'http' and not loopback:
            yield f'{name}: http://{host} uses cleartext transport for the API key; prefer HTTPS or a trusted network'
