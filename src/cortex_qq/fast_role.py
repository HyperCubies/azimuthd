"""Optional task-free QQ classification and progress summaries."""
import asyncio
import os
from pathlib import Path
import shutil
import tempfile


class FastUnavailable(ValueError):
    pass


async def call(*, prompt, system_prompt, schema, timeout=8.0, role=None, root=None, route=None,
               state_path=None, work_root=None, env=None, allow_trailing_data=False):
    """Try only the explicitly configured role/chain, in disposable native state."""
    if not role:
        raise FastUnavailable('QQ fast role is not configured')
    from cortex_harness import availability as runner
    from cortex_harness.storage_autonomy import link_ephemeral_agy_home

    route, root = route or {}, root or {}
    public = route.get('scope') == 'public'
    parent = Path(work_root or (Path(state_path).parent / 'qq-fast' if state_path else
                                Path(root.get('state_dir') or tempfile.gettempdir()) / 'qq-fast'))
    parent.mkdir(parents=True, exist_ok=True)
    original = dict(os.environ if env is None else env)
    safe = {k: v for k, v in original.items() if not k.startswith(('CORTEX_', 'STATION_', 'QQ_AGENT_'))}
    if public:
        safe = {k: v for k, v in safe.items() if k in ('PATH', 'LANG', 'LC_ALL', 'SSL_CERT_FILE')}
    with tempfile.TemporaryDirectory(prefix='structured-', dir=parent) as directory:
        work = Path(directory)
        (work / 'home').mkdir()
        safe.update(HOME=str(work / 'home'), TMPDIR=str(work), XDG_CONFIG_HOME=str(work / 'config'),
                    XDG_DATA_HOME=str(work / 'data'), CODEX_HOME=str(work / 'codex-home'))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        candidates = [role, *([] if role.get('no_fallback') else role.get('fallbacks', []))]
        for index, spec in enumerate(candidates):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            attempt = remaining / (len(candidates) - index)
            backend = spec['harness']
            model = spec['model'] if spec['model'] != 'default' else None
            executable = spec.get('executable') or root.get(backend + '_executable') or runner.DEFAULT_EXECUTABLES.get(backend)
            shared = dict(system_prompt=system_prompt, schema=schema, env=safe)
            if model:
                shared['model'] = model
            try:
                async with asyncio.timeout(attempt):
                    if backend == 'codex':
                        source = (route.get('codex_home') if public else route.get('codex_home')
                                  or original.get('CODEX_HOME') or str(Path.home() / '.codex'))
                        if not source:
                            continue
                        home = Path(safe['CODEX_HOME'])
                        home.mkdir(mode=0o700, exist_ok=True)
                        for name in ('auth.json', 'config.toml'):
                            origin = Path(source) / name
                            if origin.is_file() and (not public or origin.resolve().is_relative_to(Path(source))):
                                shutil.copyfile(origin, home / name)
                        overrides = {'model_provider': spec['provider']} if spec.get('provider') else {}
                        shared.setdefault('model', None)
                        parsed = await runner.run_codex_ephemeral_json(
                            codex_executable=executable or 'codex', native_state=work / 'native',
                            cwd=work, prompt=prompt, effort=spec.get('effort') or 'low',
                            attempt_timeout=attempt, config_overrides=overrides, **shared)
                    elif backend == 'agy':
                        source = route.get('agy_home') or (route.get('configuration') or {}).get('agy', {}).get('home')
                        if public and not source:
                            continue
                        if public:
                            # Never link a public group's credential back into another login domain.
                            names = ('antigravity-oauth-token', 'jetski_state.pbtxt', 'installation_id')
                            base = Path(source)
                            auth = base if (base / names[0]).is_file() else base / '.gemini' / 'antigravity-cli'
                            dest = Path(safe['HOME']) / '.gemini' / 'antigravity-cli'
                            dest.mkdir(mode=0o700, parents=True, exist_ok=True)
                            for name in names:
                                origin = auth / name
                                if origin.is_file() and origin.resolve().is_relative_to(base):
                                    shutil.copyfile(origin, dest / name)
                        else:
                            link_ephemeral_agy_home(safe['HOME'], source or original.get('HOME'))
                        parsed = await runner.run_agy_structured(prompt, executable=executable, cwd=str(work),
                                                                 timeout=attempt, temp_root=work, **shared)
                    elif backend == 'dsh':
                        # A public group must not inherit the host's DSH account/provider settings.
                        options = {} if public else root
                        parsed = await runner.run_dsh_structured(
                            prompt, executable=executable, dsh_home=str(work / 'dsh-home'),
                            api_key_file=options.get('dsh_api_key_file'), dsh_provider=spec.get('provider'),
                            provider_config=options, cwd=str(work), timeout=attempt, temp_root=work, **shared)
                    elif backend == 'deepseek_http':
                        parsed = await runner.run_deepseek_http_structured(
                            prompt, api_key_file=None if public else root.get('deepseek_api_key_file') or root.get('dsh_api_key_file'),
                            timeout=attempt, allow_trailing_data=allow_trailing_data, **shared)
                    else:
                        continue
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                # Never expose provider errors (which can contain prompts/credentials) to QQ.
                continue
    raise FastUnavailable('QQ fast role unavailable')


def configured(route, root=None):
    from cortex.model_roles import role_spec
    roles = (route or {}).get('model_roles') or (root or {}).get('model_roles') or {}
    return role_spec({'model_roles': roles}, 'fast') if 'fast' in roles else None
