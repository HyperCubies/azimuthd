"""Workspace-owned, opt-in harness selection; absence preserves Codex behavior."""
from cortex import paths
import json
import os
import re
import subprocess
from pathlib import Path
from cortex.model_selection import CLAUDE_MODEL_NAME, SUPPORTED_HARNESSES


MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]*')
CHANNEL_ID = re.compile(r'[CG][A-Z0-9]+')
DEFAULT_AGY_EXECUTABLE = paths.resolve_agy_executable()
_AGY_CATALOG_CACHE: dict[tuple[str, int, int], frozenset[str]] = {}


def agy_model_catalog(executable=DEFAULT_AGY_EXECUTABLE):
    """Read and cache valid AGY model IDs keyed by binary realpath + mtime."""
    try:
        resolved = os.path.realpath(str(executable))
        st = os.stat(resolved)
    except OSError:
        return frozenset()
    cache_key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _AGY_CATALOG_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        result = subprocess.run(
            [str(executable), 'models'],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    names = set()
    for line in result.stdout.splitlines():
        name, sep, _label = line.partition('\t')
        if sep and MODEL_NAME.fullmatch(name):
            names.add(name)
    catalog = frozenset(names)
    if catalog:
        _AGY_CATALOG_CACHE.clear()
        _AGY_CATALOG_CACHE[cache_key] = catalog
    return catalog


def apply_channel_model(cfg):
    """Apply an exact per-channel model override without changing routing identity."""
    models = cfg.get('channel_models')
    if models is None:
        return cfg
    if not isinstance(models, dict):
        raise ValueError('invalid channel model map')
    for channel, model in models.items():
        if (not isinstance(channel, str) or CHANNEL_ID.fullmatch(channel) is None or
                not isinstance(model, str) or MODEL_NAME.fullmatch(model) is None):
            raise ValueError('invalid channel model entry')
    conversation = cfg.get('session_key')
    parts = conversation.split(':') if isinstance(conversation, str) else []
    if len(parts) < 3 or parts[0] != cfg.get('team_id'):
        raise ValueError('invalid channel model conversation')
    model = models.get(parts[1])
    return {**cfg, 'model': model} if model is not None else cfg


def selection(cfg, conversation):
    path = Path(cfg['workspace']) / '.slack-harness.json'
    if not path.exists():
        return {'backend': 'codex'}
    value = json.loads(path.read_text())
    if (not isinstance(value, dict) or value.get('version') != 1 or
            set(value) - {'version', 'channels', 'conversations'}):
        raise ValueError('invalid harness selection')
    parts = conversation.split(':')
    if len(parts) < 3 or parts[0] != cfg['team_id']:
        raise ValueError('invalid harness conversation')
    channels, conversations = value.get('channels', {}), value.get('conversations', {})
    if not isinstance(channels, dict) or not isinstance(conversations, dict):
        raise ValueError('invalid harness routes')
    chosen = conversations.get(conversation, channels.get(parts[1], {'backend': 'codex'}))
    if (not isinstance(chosen, dict) or chosen.get('backend') not in SUPPORTED_HARNESSES or
            set(chosen) - {'backend', 'executable', 'model', 'effort'}):
        raise ValueError('invalid harness route')
    for key in ('executable', 'model', 'effort'):
        if key in chosen and (not isinstance(chosen[key], str) or not chosen[key]):
            raise ValueError('invalid harness option')
    if 'executable' in chosen and not Path(chosen['executable']).is_absolute():
        raise ValueError('harness executable must be absolute')
    return dict(chosen)


class ThreadOptionError(ValueError):
    """A user command needs correction, not a service failure/retry."""


def thread_input(text):
    """Read leading model/harness options; leave task text out of shell parsing."""
    if re.match(r'^--(?:\s|$)', text):
        return text[2:].lstrip(), None
    if __package__:
        from cortex.model_selection import MODEL_ALIASES
    else:
        from cortex.model_selection import MODEL_ALIASES
    rest = text
    model = None
    harness = None
    while True:
        if re.match(r'^--(?:\s|$)', rest):
            rest = rest[2:].lstrip()
            break
        match = re.match(r'^(?:--model|-m)(?:\s+|=)(\S+)(?:\s+|$)', rest)
        if match is not None:
            requested = match[1]
            if not CLAUDE_MODEL_NAME.fullmatch(requested):
                raise ThreadOptionError('模型名称无效；请填写 3.8f、4 或完整模型 ID。')
            model = MODEL_ALIASES.get(requested.lower(), requested)
            rest = rest[match.end():]
            continue
        if rest in ('--model', '-m') or rest.startswith(('--model=', '-m=')):
            raise ThreadOptionError('请在 --model 后填写模型，例如 --model 4 任务正文。')
        h_match = re.match(r'^--harness(?:\s+|=)(\S+)(?:\s+|$)', rest)
        if h_match is not None:
            requested_h = h_match[1].lower()
            if requested_h not in SUPPORTED_HARNESSES:
                raise ThreadOptionError('Harness 名称无效；请填写 codex、agy、dsh 或 claude。')
            harness = requested_h
            rest = rest[h_match.end():]
            continue
        if rest == '--harness' or rest.startswith('--harness='):
            raise ThreadOptionError('请在 --harness 后填写后端（codex、agy、dsh 或 claude），例如 --harness agy 任务正文。')
        break
    if harness and model:
        return rest, f'{harness}/{model}'
    return rest, (harness or model)


def bind_thread_model(cfg, conversation, model):
    """Persist one new thread's selection using the existing guarded config."""
    from cortex.atomic_config import write_json
    from cortex.config_guard import config_lock
    path = Path(cfg['workspace']) / '.slack-harness.json'
    known_agy = frozenset()
    if not model.lower().startswith('gemini-'):
        try:
            initial = selection(cfg, conversation)
        except Exception:
            initial = {'backend': 'codex'}
        if initial.get('backend') != 'agy':
            known_agy = agy_model_catalog(cfg.get('agy_executable', DEFAULT_AGY_EXECUTABLE))
    with config_lock(path):
        chosen = selection(cfg, conversation)
        if chosen['backend'] != 'agy':
            if not (model.lower().startswith('gemini-') or model in known_agy):
                raise ThreadOptionError(
                    '跨后端选模请填写有效的 AGY 模型（如 Gemini 简写 3.8f、4，或 !m list / agy models 中的完整 ID）。'
                )
            # Explicit AGY model selection affects only this new conversation.
            # A Codex executable/effort must not leak into the AGY launch.
            chosen = {'backend': 'agy'}
        data = json.loads(path.read_text()) if path.exists() else {'version': 1}
        route = {**chosen, 'model': model}
        conversations = data.setdefault('conversations', {})
        if conversations.get(conversation) != route:
            conversations[conversation] = route
            write_json(path, data)
    return route


