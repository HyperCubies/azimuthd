"""AGY Gemini API routes: reuse the configured credential and network route."""
from cortex import paths
import asyncio
import json
import os
from pathlib import Path

import httpx

DEFAULT_CONFIG = str(paths.setting('CORTEX_GEMINI_CONFIG', str(paths.config_dir() / 'llm-config.yaml')))
PROVIDER = 'gemini-api'
SUFFIX = '-api'
DEFAULT_CATALOG_TIMEOUT = 30


def provider_config(cfg):
    import yaml
    path = Path(cfg.get('gemini_api_config', DEFAULT_CONFIG))
    if not path.exists():
        return {}
    return (yaml.safe_load(path.read_text()) or {}).get('providers', {}).get('google', {})


def api_key(cfg):
    key = (cfg.get('environment') or {}).get('GEMINI_API_KEY') or os.environ.get('GEMINI_API_KEY')
    if not key:
        key = provider_config(cfg).get('api_key')
    if not key:
        raise ValueError('missing GEMINI_API_KEY')
    return key


def catalog(cfg):
    """Sync entrypoint shared by threaded Core and legacy catalog consumers."""
    key = api_key(cfg)
    env = cfg.get('environment') or {}
    proxy = cfg.get('gemini_api_proxy')
    if proxy is None:
        proxy = env.get('https_proxy') or env.get('HTTPS_PROXY')
    if proxy is None:
        proxy = provider_config(cfg).get('proxy')
    timeout = float(cfg.get('gemini_catalog_timeout', DEFAULT_CATALOG_TIMEOUT))
    return asyncio.run(_catalog(key, proxy, timeout))


async def _catalog(key, proxy, timeout):
    choices, cursor = {}, None
    # The previous socket timeout restarted for each resolved IP and page.
    # Keep its 30-second intent as a configurable whole-directory deadline.
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(proxy=proxy or None, trust_env=proxy is None,
                                     timeout=timeout) as client:
            while True:
                response = await client.get('https://generativelanguage.googleapis.com/v1beta/models',
                    params={'pageToken': cursor} if cursor else {}, headers={'x-goog-api-key': key})
                response.raise_for_status()
                data = response.json()
                for item in data.get('models', []):
                    name = item['name'].removeprefix('models/')
                    if name.startswith('gemini-') and 'generateContent' in item.get('supportedGenerationMethods', []):
                        choice = name + SUFFIX
                        choices[choice] = {'backend': 'agy', 'model': choice, 'provider': PROVIDER,
                                           'display_name': item.get('displayName', name) + ' (API计费)'}
                cursor = data.get('nextPageToken')
                if not cursor:
                    return choices


def launch(cfg, command, env):
    if cfg.get('provider') != PROVIDER:
        return command, env
    model = cfg['model']
    if not model.endswith(SUFFIX):
        raise ValueError('invalid Gemini API model route')
    settings = {'modelProvider': 'gemini', 'customModelsConfig': {'customModels': {
        model: {'modelName': 'gemini-api://' + model[:-len(SUFFIX)], 'label': model + ' (API计费)'}}}}
    env = dict(env, GEMINI_API_KEY=api_key(cfg))
    return [command[0], '--settings', json.dumps(settings), *command[1:]], env
