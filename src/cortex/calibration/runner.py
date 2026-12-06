"""Adapters to one-shot structured transports, never a task/computer session."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

from cortex import paths
from cortex_harness import availability as providers
from cortex_harness.dsh_provider import (
    DEFAULT_DSH_MODEL, configured_key_file, provider, route_provider,
)


HARNESSES = ("mock", "dsh", "codex", "agy")


def selection(cfg, harness=None, model=None):
    backend = harness or cfg.get("preferred_harness") or "mock"
    if backend not in HARNESSES:
        raise ValueError(f"unsupported calibration harness: {backend}")
    route = (cfg.get("harnesses") or {}).get(backend) or {}
    effective = {**cfg}
    if backend != cfg.get("preferred_harness", backend):
        for key in ("model", "provider", "effort"):
            effective.pop(key, None)
    for key, value in route.items():
        effective.setdefault(key, value)
    effective["executable"] = route.get("executable") or effective.get(f"{backend}_executable")
    effective["environment"] = {**(cfg.get("environment") or {}), **(route.get("environment") or {})}
    return backend, model or effective.get("model"), effective


def _mock(prompt):
    req = json.loads(prompt)
    history = req["dialogue"]
    questions = [
        ("explanation_intent", "交摘要时，你想看多详细？", ["直接给摘要", "加一句白话理由", "附逻辑和验证"],
         ["none", "plain_why", "technical_detail"]),
        ("error_framing", "卡住时，希望我怎么汇报？", ["只说怎么继续", "加一句白话原因", "附相关诊断"],
         ["action_only", "plain_cause_action", "raw_diagnostic"]),
        ("probing", "可逆的小事，你希望我怎么开始？", ["先给可改初稿", "有重大取舍才先问", "带建议先对齐"],
         ["draft_first", "high_rework_only", "ask_first"]),
    ]
    if not req["must_finish"] and len(history) < len(questions):
        axis, scene, options, _ = questions[len(history)]
        return {"kind": "ask", "axis": axis, "scene": scene, "options": options, "covered": []}
    profile = dict(req.get("previous_draft", {}))
    for i, row in enumerate(history, 1):
        for axis, _, options, values in questions:
            if row["axis"] == axis and row.get("selected_option") in options:
                value = values[options.index(row["selected_option"])]
                profile[axis] = [{"when": "default", "value": value, "behavior": options[options.index(row["selected_option"])], "turn": i}]
    if history[-1]["axis"] == "revision":
        answer = history[-1]["answer"]
        for axis, expressions in (("presentation_order", {"先给背景": "context_first", "先给结果": "result_first"}),
                                  ("error_framing", {"只说怎么继续": "action_only", "加一句白话原因": "plain_cause_action"})):
            for expression, value in expressions.items():
                if expression in answer:
                    profile[axis] = [{"when": "default", "value": value, "behavior": expression, "turn": len(history)}]
    return {"kind": "finish", "confirmation_card_zh": "候选表达偏好", "audience_profile": profile}


def _copy_login(source, dest):
    if source.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        dest.chmod(0o600)


def build_runner(cfg, *, harness=None, model=None):
    backend, chosen, settings = selection(cfg, harness, model)
    transport_env = {**os.environ, **settings["environment"]}
    # Native calls inherit transport and locale, not task leases or unrelated credentials.
    portable = ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
                "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                "https_proxy", "http_proxy", "all_proxy", "no_proxy")
    env = {k: transport_env[k] for k in portable if k in transport_env}

    async def call(system, prompt):
        if backend == "mock":
            return json.dumps(_mock(prompt), ensure_ascii=False)
        with tempfile.TemporaryDirectory(prefix="azimuth-calibrate-") as base:
            work = Path(base)
            async with asyncio.timeout(120):
                if backend == "dsh":
                    spec = provider(route_provider(settings), settings)
                    provider_env = {**env, **{k: transport_env[k] for k in (spec.api_key_env, spec.base_url_env)
                                               if k and k in transport_env}}
                    provider_env["HOME"] = base
                    if spec.base_url_env and (url := settings.get(spec.base_url_config)):
                        provider_env[spec.base_url_env] = url
                    parsed = await providers.run_dsh_structured(
                        prompt, system_prompt=system, model=chosen or DEFAULT_DSH_MODEL,
                        executable=settings.get("executable") or paths.resolve_dsh_executable(settings),
                        dsh_home=str(work / "dsh"), dsh_provider=spec.name, provider_config=settings,
                        api_key_file=configured_key_file(spec, settings) or spec.default_key_file,
                        env=provider_env, temp_root=base, timeout=100)
                elif backend == "agy":
                    _copy_login(paths.resolve_agy_cli_dir(settings) / "antigravity-oauth-token",
                                work / ".gemini/antigravity-cli/antigravity-oauth-token")
                    parsed = await providers.run_agy_structured(
                        prompt, system_prompt=system, model=chosen or providers.AGY_FAST_MODEL,
                        executable=settings.get("executable") or paths.resolve_agy_executable(settings),
                        env={**env, "HOME": base, "XDG_CONFIG_HOME": str(work / "config")},
                        temp_root=base, timeout=100, no_tools=True)
                else:
                    from cortex_harness.custom_provider import (
                        codex_custom_overrides, codex_route_provider, definition, upstream_model_id,
                    )
                    home = work / "codex"
                    name = codex_route_provider(settings)
                    codex_env = {**env, "HOME": base, "CODEX_HOME": str(home)}
                    route = definition(name, settings)
                    changes = {}
                    if route is not None:
                        from cortex_harness.common import load_env_value
                        from cortex_harness.custom_provider import resolve_credentials
                        key_env, key, _ = resolve_credentials(route, transport_env, load_env_value)
                        if not key:
                            raise ValueError("missing credential for selected Codex provider")
                        changes = codex_custom_overrides(settings, transport_env)
                        codex_env[key_env] = key
                    elif name not in (None, "openai", "codex"):
                        raise ValueError("unknown Codex calibration provider")
                    elif key := (transport_env.get("CODEX_API_KEY") or transport_env.get("OPENAI_API_KEY")):
                        # Codex's file-backed API-key login works in app-server
                        # too. Use exactly one explicit key, never a second
                        # environment key or the account login alongside it.
                        home.mkdir(mode=0o700)
                        auth = home / "auth.json"
                        auth.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": key}), encoding="utf-8")
                        auth.chmod(0o600)
                    else:
                        _copy_login(paths.resolve_codex_home(settings) / "auth.json", home / "auth.json")
                    parsed, _ = await providers.run_codex_ephemeral_json(
                        codex_executable=settings.get("executable") or paths.resolve_codex_executable(settings),
                        native_state=home, cwd=work, env=codex_env, model=upstream_model_id(chosen, name) or None,
                        system_prompt=system, prompt=prompt, attempt_timeout=100, config_overrides=changes)
        return json.dumps(parsed, ensure_ascii=False)
    return call
