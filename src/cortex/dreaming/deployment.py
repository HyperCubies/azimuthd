"""Load the host-owned settings for the scheduled Dreaming command suite.

The generic job CLI does not use these settings. Legacy scheduled commands share
one deployment per process so their cursor and request-key formats stay intact.
"""
import json
from functools import cache
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

_deployment = None


def configure(path):
    global _deployment
    path = Path(path).resolve(strict=True)
    if _deployment is not None:
        if _deployment[0] != path:
            raise ValueError("Scheduled Dreaming is already configured in this process")
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Expected scheduled Dreaming deployment version 1")
    _deployment = path, data


_MISSING = object()


def setting(name, default=_MISSING):
    if _deployment is None:
        raise RuntimeError("Configure scheduled Dreaming before importing a scheduled command")
    return _deployment[1][name] if default is _MISSING else _deployment[1].get(name, default)


def prompt_template(name: str) -> str:
    templates = setting("prompts")
    if not isinstance(templates, dict) or name not in templates or not isinstance(templates[name], str):
        raise KeyError(f"Missing scheduled Dreaming prompt template: {name}")
    return templates[name]


def render_prompt(name: str, /, **context) -> str:
    return prompt_template(name).format_map(context)


@cache
def load_repo_audit(path: Path):
    loader = SourceFileLoader("scheduled_repo_maint_audit", str(path))
    spec = spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError(f"Unable to load {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module
