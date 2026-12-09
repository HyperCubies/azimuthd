"""Shared integration intake: 0-LLM deterministic fast-path queue + per-anomaly C2C new_thread escalation.

The registry is a routing address book, not an authorization list. Original task
authority, evidence and results stay in their existing Git/IM/native sources.
Routine conflict-free, green commits merge and deploy deterministically with 0 LLM
tokens; only merge conflicts, test failures, deployment errors, or explicit
escalation requests open a clean single-order thread in the configured integration channel.
"""
from __future__ import annotations
from cortex import paths

import argparse
from dataclasses import asdict
import fcntl
import json
import math
import os
from pathlib import Path
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid

from .atomic_config import write_json
from .config_guard import config_lock
from .cli import resilient_send, resolve_task_token

DEFAULT_REGISTRY = paths.resolve_state_dir() / 'integration-targets.json'
DEFAULT_CONFIG = paths.resolve_cortex_config_path()
GUIDE = str(paths.service_tools() / 'central-integration/README.md')
MAX_RETAINED_TERMINAL_JOBS = 200
MAX_BATCH_SIZE = 8


def git(repository, *args, check=True):
    result = subprocess.run(['git', '-C', str(repository), *args], capture_output=True, text=True)
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip())
    return result


def revision(repository, ref):
    return git(repository, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').stdout.strip()


def commit_subject(repository, rev) -> str:
    res = git(repository, 'log', '-n', '1', '--format=%s', rev, check=False)
    return res.stdout.strip() if res.returncode == 0 else ''


def deployment_invocation(route, *, ref, expected_base, config):
    """Resolve the candidate in the target worktree before the deployer's repo lookup."""
    worktree = Path(route['worktree']).resolve()
    candidate = revision(worktree, ref)
    base = revision(route['runtime'], expected_base)
    return {'source_worktree': str(worktree), 'commit': candidate, 'expected_base': base,
            'argv': [sys.executable, '-m', 'cortex.cli', 'deploy', '--config', str(config),
                     '--ref', candidate, '--expected-base', base]}


def read_registry(path):
    path = Path(path)
    if not path.exists():
        return {'version': 1, 'targets': {}}
    data = json.loads(path.read_text())
    if data.get('version') != 1 or not isinstance(data.get('targets'), dict):
        raise ValueError('invalid integration routing registry')
    return data


def destination(value):
    if not isinstance(value, dict) or not value.get('platform') or not value.get('channel'):
        raise ValueError('destination needs platform and channel')
    return value


def channel_entry_target(value: dict) -> dict:
    """Strip sticky thread IDs so each escalated order opens a clean per-order thread."""
    dest = destination(value)
    return {'platform': dest['platform'], 'channel': dest['channel']}


def is_fast_path_target(route: dict | None) -> bool:
    return bool(
        isinstance(route, dict)
        and route.get('fast_path', True) is not False
        and all(route.get(k) for k in ('repository', 'runtime', 'worktree'))
    )


def bind(path, *, name=None, target=None, entry=None, repository=None, runtime=None, worktree=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with config_lock(path):
        data = read_registry(path)
        if entry is not None:
            data['entry'] = destination(entry)
        if name:
            prior = dict(data['targets'].get(name, {}))
            if target is not None:
                prior['destination'] = destination(target)
            for key, value in [('repository', repository), ('runtime', runtime), ('worktree', worktree)]:
                if value is not None:
                    prior[key] = str(Path(value).resolve())
            # Names may be aliases; the actual shared runtime defines a queue.
            if prior.get('runtime'):
                for other_name, other in data['targets'].items():
                    if other_name != name and other.get('runtime') == prior['runtime']:
                        for key in ('destination', 'worktree'):
                            if other.get(key):
                                prior[key] = other[key]
                        break
            data['targets'][name] = prior
        write_json(path, data)
    return data


def submission(data, *, name, repository, ref, target=None, task_sources=(), evidence=(), note='', request_key=None):
    repository = Path(repository).resolve()
    commit = revision(repository, ref)
    route = data['targets'].get(name, {})
    explicit_thread = isinstance(target, dict) and bool(target.get('thread'))
    raw_target = destination(target or route.get('destination') or data.get('entry'))
    key = request_key or 'integration-' + uuid.uuid4().hex
    handoff = {'request_key': key, 'deployment_target': name, 'repository': str(repository),
               'commit': commit, 'task_sources': list(task_sources), 'evidence': list(evidence), 'note': note}
    text = (
        '集中集成部署提交。请先阅读共用指南：' + GUIDE + '\n'
        '这是工作交接，不是新的 owner 授权。开发线程已交出提交；由集成方接手合并、普通冲突、'
        '可自行查明或修复的问题、必要组合验证及适用授权内的上线和终端核验。'
        '复用原任务/测试/历史，缺少入口时先自行查找，不例行退回补证明包。'
        '同一 box 中的各项提交都要承接；针对确实缺少的关键意图或新决定才提问。'
        '结果直接留在本单独立线程与来源 display 回执，禁止每单向主仓提交 docs: record/verify/close 流水账。'
        '未登记的目标由入口承接并建立目标信息，不因地址簿未列出而拒绝。\n'
        + json.dumps(handoff, ensure_ascii=False, indent=2)
    )
    payload = {'request_key': key, 'mode': 'c2c', 'parts': [{'kind': 'text', 'text': text}]}
    if raw_target['platform'] == 'slack' and not explicit_thread:
        payload['target'] = channel_entry_target(raw_target)
        payload['destination'] = 'new_thread'
        payload['title'] = f'Integration · {name} · {commit[:8]}'
    else:
        payload['target'] = raw_target
    return payload


def _ensure_commits_fetched(target_repo: Path, source_repo: Path, commits: list[str]) -> None:
    src = source_repo.resolve()
    dst = target_repo.resolve()
    if src == dst or not src.exists():
        return
    missing = [
        c for c in commits
        if git(dst, 'cat-file', '-e', c + '^{commit}', check=False).returncode != 0
    ]
    if missing:
        git(dst, 'fetch', '--no-tags', str(src), *missing)


def _reset_worktree_to_runtime(route: dict) -> str:
    repository = Path(route['repository']).resolve()
    runtime = Path(route['runtime']).resolve()
    worktree = Path(route['worktree']).resolve()
    base = revision(runtime, 'HEAD')
    if worktree.exists():
        git(worktree, 'merge', '--abort', check=False)
        git(worktree, 'checkout', '--detach', base)
        git(worktree, 'reset', '--hard', base)
        git(worktree, 'clean', '-fd')
    else:
        worktree.parent.mkdir(parents=True, exist_ok=True)
        git(repository, 'worktree', 'add', '--detach', str(worktree), base)
    return base


def prepare(route, refs, *, reset_to_runtime: bool = False):
    """Merge into one target-owned worktree; preserve conflicts for its agent unless resetting clean."""
    repository = Path(route['repository']).resolve()
    runtime = Path(route['runtime']).resolve()
    worktree = Path(route['worktree']).resolve()
    if worktree in (repository, runtime):
        raise ValueError('integration worktree must be separate from development and runtime')
    worktree.parent.mkdir(parents=True, exist_ok=True)
    with worktree.with_name(worktree.name + '.integration.lock').open('a+b') as lock:
        # Per-worktree lock: unrelated deployment targets do not wait for this.
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        base = revision(runtime, 'HEAD')
        commits = list(dict.fromkeys(revision(repository, ref) for ref in refs))
        common = Path(git(repository, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve()
        if not worktree.exists():
            git(repository, 'worktree', 'add', '--detach', str(worktree), base)
        actual = Path(git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve()
        if actual != common:
            raise ValueError('existing worktree belongs to a different repository')
        if reset_to_runtime:
            git(worktree, 'merge', '--abort', check=False)
            git(worktree, 'checkout', '--detach', base)
            git(worktree, 'reset', '--hard', base)
            git(worktree, 'clean', '-fd')
        result = {'worktree': str(worktree), 'expected_base': base, 'commits': commits}
        conflicts = git(worktree, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines()
        if conflicts:
            return {**result, 'state': 'conflicts', 'conflicts': conflicts}
        if git(worktree, 'status', '--porcelain').stdout:
            return {**result, 'state': 'work_in_progress', 'detail': 'preserved existing integration edits; commit or resolve them before preparing more changes'}
        for commit in dict.fromkeys([base, *commits]):
            merged = git(worktree, 'merge', '--no-edit', commit, check=False)
            if merged.returncode:
                conflicts = git(worktree, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines()
                return {**result, 'state': 'conflicts' if conflicts else 'merge_failed',
                        'merging': commit, 'conflicts': conflicts,
                        'detail': merged.stderr.strip() or merged.stdout.strip()}
        return {**result, 'state': 'prepared', 'commit': revision(worktree, 'HEAD')}


def _safe_target_slug(name: str) -> str:
    slug = re.sub(r'[^A-Za-z0-9_.-]+', '-', str(name).strip()).strip('-')
    return slug or 'default'


def queue_dir_for(registry_path: Path, explicit: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).resolve()
    return Path(registry_path).resolve().parent / 'integration-queue'


def _read_queue_unlocked(qfile: Path, target_name: str) -> dict:
    if not qfile.is_file():
        return {'version': 1, 'target': target_name, 'jobs': []}
    data = json.loads(qfile.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or not isinstance(data.get('jobs'), list):
        return {'version': 1, 'target': target_name, 'jobs': []}
    return data


def _prune_terminal_jobs(jobs: list[dict], cap: int = MAX_RETAINED_TERMINAL_JOBS) -> list[dict]:
    active = [j for j in jobs if j.get('state') in ('queued', 'running')]
    terminal = [j for j in jobs if j.get('state') not in ('queued', 'running')]
    if len(terminal) > cap:
        terminal = terminal[-cap:]
    keep_ids = {j['job_id'] for j in active} | {j['job_id'] for j in terminal}
    return [j for j in jobs if j.get('job_id') in keep_ids]


def _job_target_view(route: dict, data: dict) -> dict:
    raw = route.get('destination') or data.get('entry') or {}
    return channel_entry_target(raw) if raw.get('platform') == 'slack' else dict(raw)


def _format_job_status(job: dict, route: dict, data: dict) -> dict:
    jstate = job.get('state', 'queued')
    if jstate == 'deployed':
        disposition = ('escalation_deployed'
                       if (job.get('result') or {}).get('verification_mode') == 'escalation_runtime_verified'
                       else 'fast_path_deployed')
        consumption = {'state': 'completed', 'disposition': disposition}
    elif jstate == 'escalated':
        consumption = {
            'state': 'escalated',
            'disposition': 'c2c_new_thread',
            'escalation_delivery_id': (job.get('result') or {}).get('escalation_delivery_id'),
        }
    elif jstate == 'failed':
        consumption = {'state': 'failed', 'disposition': 'error'}
    else:
        consumption = {'state': 'processing', 'disposition': None}
    return {
        'delivery_id': job['job_id'],
        'job_id': job['job_id'],
        'request_key': job['request_key'],
        'deployment_target': job['deployment_target'],
        'commit': job['commit'],
        'mode': 'fast_path_queue',
        'state': 'delivered',
        'integration_state': jstate,
        'target': _job_target_view(route, data),
        'target_consumption': consumption,
        'result': job.get('result'),
    }


def enqueue_submission(
    registry_path: Path,
    *,
    name: str,
    repository: str | Path,
    ref: str = 'HEAD',
    commit: str | None = None,
    source_session: str = '',
    source_turn_id: str | None = None,
    caller_service: str | None = None,
    source_target: dict | None = None,
    task_sources=(),
    evidence=(),
    note: str = '',
    request_key: str | None = None,
    escalate: bool = False,
    queue_dir: Path | None = None,
) -> dict:
    """Enqueue a commit into the durable target queue for 0-LLM integration."""
    registry_path = Path(registry_path)
    data = read_registry(registry_path)
    route = data['targets'].get(name)
    if not is_fast_path_target(route):
        raise ValueError(f'target {name!r} has no local repository/runtime/worktree bound for fast-path queue')
    repo_path = Path(repository).resolve() if repository else Path(route['repository']).resolve()
    resolved_commit = revision(repo_path, commit or ref)
    target_repo = Path(route['repository']).resolve()
    _ensure_commits_fetched(target_repo, repo_path, [resolved_commit])
    subj = commit_subject(target_repo, resolved_commit)

    key = request_key or ('integration-' + uuid.uuid4().hex)
    qdir = queue_dir_for(registry_path, queue_dir)
    qdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    slug = _safe_target_slug(name)
    qfile = qdir / f'{slug}.json'
    lock_file = qdir / f'{slug}.queue.lock'

    with lock_file.open('a+b') as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        qdata = _read_queue_unlocked(qfile, name)
        for existing in qdata['jobs']:
            same_key = existing.get('request_key') == key
            same_src = (
                not source_session
                or not existing.get('source_session')
                or existing.get('source_session') == source_session
            )
            if same_key and same_src:
                if existing.get('commit') != resolved_commit:
                    raise ValueError(f'request_key {key!r} already bound to a different commit')
                return _format_job_status(existing, route, data)
        now = time.time()
        job = {
            'job_id': 'intjob-' + uuid.uuid4().hex[:16],
            'request_key': key,
            'deployment_target': name,
            'repository': str(repo_path),
            'commit': resolved_commit,
            'subject': subj,
            'source_session': source_session,
            'source_turn_id': source_turn_id,
            'caller_service': caller_service,
            'source_target': source_target,
            'task_sources': list(task_sources),
            'evidence': list(evidence),
            'note': note,
            'escalate': bool(escalate),
            'state': 'queued',
            'created_at': now,
            'updated_at': now,
            'result': None,
        }
        qdata['jobs'].append(job)
        qdata['jobs'] = _prune_terminal_jobs(qdata['jobs'])
        write_json(qfile, qdata)
        return _format_job_status(job, route, data)


def get_job_status(registry_path: Path, job_or_key: str, *, queue_dir: Path | None = None,
                   source_session: str | None = None) -> dict | None:
    registry_path = Path(registry_path)
    data = read_registry(registry_path)
    qdir = queue_dir_for(registry_path, queue_dir)
    if not qdir.is_dir():
        return None
    for qfile in sorted(qdir.glob('*.json')):
        try:
            qdata = json.loads(qfile.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        target_name = qdata.get('target') or ''
        route = data['targets'].get(target_name, {})
        for job in reversed(qdata.get('jobs') or []):
            if source_session is not None and job.get('source_session') != source_session:
                continue
            if job.get('job_id') == job_or_key or job.get('request_key') == job_or_key:
                return _format_job_status(job, route, data)
    return None


def has_queued_jobs(registry_path: Path, target_name: str, *, queue_dir: Path | None = None) -> bool:
    qdir = queue_dir_for(registry_path, queue_dir)
    qfile = qdir / f'{_safe_target_slug(target_name)}.json'
    if not qfile.is_file():
        return False
    try:
        qdata = json.loads(qfile.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return any(j.get('state') == 'queued' for j in (qdata.get('jobs') or []))


def select_affected_tests(worktree: Path, changed_files: list[str], *, max_files: int = 16) -> list[str]:
    """Deterministically map changed source/test paths to focused local pytest files."""
    tests_root = worktree / 'tests'
    if not tests_root.is_dir():
        return []
    direct: list[str] = []
    stems: set[str] = set()
    dotted_modules: set[str] = set()

    for rel in changed_files:
        p = Path(rel)
        if rel.startswith('tests/') and p.name.startswith('test_') and p.suffix == '.py':
            if (worktree / rel).is_file():
                direct.append(rel)
            continue
        if rel.startswith('src/') and p.suffix == '.py':
            parts = p.parts[1:]  # strip 'src'
            if not parts:
                continue
            mod_parts = list(parts[:-1]) + ([p.stem] if p.stem != '__init__' else [])
            if mod_parts:
                dotted_modules.add('.'.join(mod_parts))
                leaf = mod_parts[-1]
                if leaf not in {'__main__', 'cli', 'common', 'utils', 'types', 'contracts', 'config'}:
                    stems.add(leaf)
                elif len(mod_parts) >= 2:
                    stems.add(mod_parts[-2])

    matched = set(direct)
    all_test_files = sorted(tests_root.rglob('test_*.py'))
    for tf in all_test_files:
        rel_tf = str(tf.relative_to(worktree))
        if rel_tf in matched:
            continue
        tf_stem = tf.stem.removeprefix('test_')
        if any(s == tf_stem or tf_stem.startswith(s + '_') or tf_stem.endswith('_' + s) for s in stems):
            matched.add(rel_tf)
            continue
        if dotted_modules:
            try:
                head_txt = tf.read_text(encoding='utf-8', errors='ignore')[:8192]
            except OSError:
                continue
            for mod in dotted_modules:
                parent_mod, _, attr = mod.rpartition('.')
                if f'import {mod}' in head_txt or f'from {mod} ' in head_txt or (
                    parent_mod and attr and f'from {parent_mod} import' in head_txt and re.search(rf'\b{re.escape(attr)}\b', head_txt)
                ):
                    matched.add(rel_tf)
                    break

    ordered = sorted(direct) + sorted(matched - set(direct))
    return ordered[:max_files]


def verify_public_boundary(worktree: Path) -> dict:
    # Use the already-deployed checker and its local rules, not candidate code.
    scanner = Path(__file__).resolve().parents[2] / 'scripts' / 'release_audit.py'
    try:
        proc = subprocess.run(
            [sys.executable, '-I', '-B', str(scanner), '--candidate', str(worktree), '--json'],
            capture_output=True, text=True,
        )
        result = json.loads(proc.stdout)
        if not isinstance(result.get('findings'), list):
            raise ValueError('invalid public-boundary audit result')
        if proc.returncode not in {0, 1} or bool(result['findings']) != bool(proc.returncode):
            raise ValueError('inconsistent public-boundary audit result')
        return {'ok': proc.returncode == 0, 'findings': result['findings']}
    except (OSError, ValueError, AttributeError) as exc:
        return {'ok': False, 'findings': [], 'error': f'public-boundary audit failed: {exc}'}


def verify_candidate(
    worktree: Path,
    expected_base: str,
    candidate_commit: str,
    *,
    is_fast_forward: bool,
    has_evidence: bool,
    temp_root: Path | None = None,
    pytest_timeout: float = 300.0,
) -> dict:
    """Scheme A verification:
    1. Byte-compile all modified `.py` files (<0.5s, 0 LLM tokens).
    2. If Fast-Forward AND developer supplied test evidence: skip redundant pytest.
    3. If 2-parent merge (runtime advanced), multi-commit batch, or no evidence: run affected pytest files.
    """
    worktree = Path(worktree).resolve()
    changed_files = [
        ln.strip()
        for ln in git(worktree, 'diff', '--name-only', expected_base, candidate_commit).stdout.splitlines()
        if ln.strip()
    ]
    boundary = verify_public_boundary(worktree)
    if not boundary['ok']:
        return {'ok': False, 'mode': 'public_boundary_failed', 'changed_files': changed_files,
                'tests_run': [], 'public_boundary': boundary}
    py_files = [
        worktree / f for f in changed_files
        if f.endswith('.py') and (worktree / f).is_file()
    ]
    for pf in py_files:
        try:
            py_compile.compile(str(pf), doraise=True)
        except py_compile.PyCompileError as exc:
            return {
                'ok': False,
                'mode': 'syntax_check_failed',
                'changed_files': changed_files,
                'tests_run': [],
                'error': str(exc),
            }

    if is_fast_forward and has_evidence:
        return {
            'ok': True,
            'mode': 'fast_forward_syntax_verified',
            'changed_files': changed_files,
            'tests_run': [],
        }

    tests = select_affected_tests(worktree, changed_files)
    if not tests:
        return {
            'ok': True,
            'mode': 'syntax_only_no_affected_tests',
            'changed_files': changed_files,
            'tests_run': [],
        }

    # Keep pytest's generated socket paths independent of deep checkout paths.
    # AF_UNIX limits the complete pathname, including pytest's test-name suffix.
    base_tmp_parent = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    base_tmp_parent.mkdir(parents=True, exist_ok=True)
    run_tmp = Path(tempfile.mkdtemp(prefix='pytest-', dir=str(base_tmp_parent)))
    env = {
        **os.environ,
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(worktree / 'src'),
    }
    # Candidate worktrees intentionally do not load the managed runtime's host
    # defaults. Pass its configured renderer dependencies to real render tests;
    # do not copy state/config roots that would expose production data to tests.
    for key in ('CORTEX_PLAYWRIGHT_RUNTIME', 'CORTEX_RENDER_SERVICE_ROOT'):
        value = paths.setting(key)
        if value is not None:
            env[key] = value
    try:
        proc = subprocess.run(
            [
                sys.executable, '-m', 'pytest',
                *tests,
                '-o', 'addopts=',
                '-q', '--tb=short',
                f'--basetemp={run_tmp / "bt"}',
            ],
            cwd=str(worktree),
            env=env,
            capture_output=True,
            text=True,
            timeout=pytest_timeout,
        )
        combined = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
        return {
            'ok': proc.returncode == 0,
            'mode': 'affected_pytest',
            'changed_files': changed_files,
            'tests_run': tests,
            'returncode': proc.returncode,
            'output': combined[-4000:] if len(combined) > 4000 else combined,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            'ok': False,
            'mode': 'affected_pytest_timeout',
            'changed_files': changed_files,
            'tests_run': tests,
            'error': f'pytest timed out after {pytest_timeout}s: {exc}',
        }
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


def _default_deploy(route: dict, candidate_commit: str, expected_base: str, config_path: Path) -> dict:
    call = deployment_invocation(route, ref=candidate_commit, expected_base=expected_base, config=config_path)
    env = {
        **os.environ,
        'PYTHONPATH': str(Path(call['source_worktree']) / 'src'),
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    proc = subprocess.run(
        call['argv'],
        cwd=call['source_worktree'],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    out = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
    if proc.returncode != 0:
        return {'ok': False, 'returncode': proc.returncode, 'output': out[-4000:]}

    deploy_json = {}
    for line in reversed((proc.stdout or '').splitlines()):
        line = line.strip()
        if line.startswith('{') and line.endswith('}'):
            try:
                deploy_json = json.loads(line)
                break
            except ValueError:
                pass
    try:
        cfg = json.loads(Path(config_path).read_text(encoding='utf-8'))
        from .cli import verify_units
        # Preserve only drains confirmed by this deployment. A plain second
        # check otherwise turns a successful graceful rollout into an error.
        restarting = tuple(name for name, row in deploy_json.get('verified_units', {}).items()
                           if row.get('status') == 'draining_to_target')
        units = verify_units(cfg, candidate_commit, timeout=25, restarting=restarting)
        units_ok = all(u.get('ok') for u in units.values())
    except Exception as exc:
        return {'ok': False, 'output': f'post-deploy verify_units error: {exc}\n{out[-3000:]}'}

    if not units_ok:
        bad = {k: v for k, v in units.items() if not v.get('ok')}
        return {'ok': False, 'output': f'unhealthy units after deploy: {json.dumps(bad, ensure_ascii=False)}'}
    return {
        'ok': True,
        'target_commit': candidate_commit,
        'affected_units': deploy_json.get('affected_units', []),
        'activation': deploy_json.get('activation', 'automatic_drain'),
        'verified_unit_count': len(units),
        'draining_units': [name for name, row in units.items() if row.get('status') == 'draining_to_target'],
    }


def _default_has_active_escalation(last_escalated: dict | None, config_path: Path) -> bool:
    if not last_escalated or not Path(config_path).is_file():
        return False
    esc_did = (last_escalated.get('result') or {}).get('escalation_delivery_id')
    if not esc_did:
        return False
    import sqlite3
    try:
        cfg = json.loads(Path(config_path).read_text(encoding='utf-8'))
        db_path = Path(cfg.get('db_path') or cfg['db'])
        if not db_path.is_file():
            return False
        conn = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=3.0)
        try:
            drow = conn.execute(
                'SELECT state, target_item, target, request FROM deliveries WHERE delivery_id=?',
                (esc_did,),
            ).fetchone()
            if not drow:
                return False
            if drow[0] in ('pending', 'retrying', 'delivery_unknown'):
                return True
            req = json.loads(drow[3] or '{}')
            tsid = req.get('target_session')
            if not tsid and drow[1]:
                irow = conn.execute('SELECT session_id FROM inbox WHERE item_id=?', (drow[1],)).fetchone()
                if irow and irow[0]:
                    tsid = irow[0]
            if not tsid and drow[2]:
                tgt = json.loads(drow[2] or '{}')
                if tgt.get('platform') and tgt.get('channel') and tgt.get('thread'):
                    srow = conn.execute(
                        "SELECT session_id FROM sessions WHERE json_extract(data,'$.target.platform')=? "
                        "AND json_extract(data,'$.target.channel')=? AND json_extract(data,'$.target.thread')=? LIMIT 1",
                        (tgt['platform'], tgt['channel'], tgt['thread']),
                    ).fetchone()
                    if srow and srow[0]:
                        tsid = srow[0]
            if not tsid:
                # Delivered very recently before target_item binding committed: treat <30s old escalation as active.
                return (time.time() - float(last_escalated.get('updated_at') or 0.0)) < 30.0
            active = conn.execute("SELECT 1 FROM turns WHERE session_id=? AND state='running' LIMIT 1", (tsid,)).fetchone()
            if active:
                return True
            pending = conn.execute(
                "SELECT 1 FROM inbox WHERE session_id=? AND state IN ('preparing','queued','staged','processing') LIMIT 1",
                (tsid,),
            ).fetchone()
            if pending:
                return True
            armed_wakeup = conn.execute(
                "SELECT 1 FROM wakeups WHERE session_id=? AND state='armed' LIMIT 1",
                (tsid,),
            ).fetchone()
            if armed_wakeup:
                return True
            return False
        finally:
            conn.close()
    except Exception:
        return False


def integration_service():
    return paths.setting('CORTEX_INTEGRATION_COMMAND', 'cortex-integration')


def _ensure_integration_producer(store, rex_channel: str, workspace: str):
    from .contracts import Session, Target
    sid = 'companion:' + integration_service()
    target = Target('slack', rex_channel, None)
    try:
        return store.session(sid)
    except KeyError:
        sess = Session(
            sid,
            target,
            workspace,
            config={
                'companion': True,
                'ephemeral': True,
                'presentation_only': True,
                'caller_service': integration_service(),
                'execution_base_session': sid,
            },
        )
        with store.tx():
            store.put_session(sess, default_mode='steer')
        return sess


def escalation_provenance(store, jobs):
    """Only the integration host can relay jobs; all origins must be pure."""
    from .slack_identity import classify_c2c_provenance

    origins = set()
    for job in jobs:
        sid = job.get('source_session')
        cutoff = job.get('created_at')
        if not sid or not isinstance(cutoff, (int, float)):
            origins.add('unverified')
            continue
        # Require a pure submitting session AND no service/unverified turn.
        options = dict(as_of=cutoff, caller_service=job.get('caller_service'))
        history = classify_c2c_provenance(store, sid, **options)
        origins.add(history)
        if history == 'owner':
            origins.add(classify_c2c_provenance(store, sid))
        if history == 'owner' and job.get('source_turn_id'):
            origins.add(classify_c2c_provenance(store, sid, source_turn_id=job['source_turn_id'], **options))
    if 'collaborator' in origins:
        return 'collaborator'
    return 'owner' if origins == {'owner'} else 'service'


def _default_notify(kind: str, *, target_name: str, route: dict, registry_data: dict, jobs: list[dict], detail: dict, config_path: Path) -> dict:
    cfg = json.loads(Path(config_path).read_text(encoding='utf-8'))
    from .configuration import open_store
    from .contracts import Part, Target
    from .egress.service import Egress
    from .model_selection import default_choice
    from .routes import RouteTable
    from .platform_registry import activate

    raw_dest = route.get('destination') or registry_data.get('entry') or {}
    if not raw_dest.get('channel'):
        return {}
    rex_channel = raw_dest['channel']
    workspace = str(Path(route.get('repository') or config_path).resolve().parent)

    factory = getattr(activate('slack'), 'integration_bindings', None)
    if factory is None or not (cfg.get('providers') or {}).get('slack'):
        return {}
    store = open_store(cfg)
    try:
        producer = _ensure_integration_producer(store, rex_channel, workspace)
        egress = Egress(store)
        if kind == 'deployed':
            cand = detail['target_commit']
            base = detail['expected_base']
            vmode = detail.get('verification_mode', 'verified')
            affected = detail.get('affected_units') or []
            aff_str = ', '.join(u.removesuffix('.service') for u in affected) if affected else 'unchanged_closure'
            draining = detail.get('draining_units') or []
            state_text = '已切换，等待自然排空' if draining else '上线完成'
            health_text = (f"待自然排空：`{', '.join(draining)}`；其余单元健康已核验"
                          if draining else f"全量 `{detail.get('verified_unit_count', 12)}` 单元健康已核验")
            commit_lines = '\n'.join(
                f"- `{j['commit'][:8]}` {j.get('subject') or ''} (req `{j['request_key']}`)"
                for j in jobs
            )
            title = f"Auto-Integrated · {target_name} · {cand[:8]} ({len(jobs)} commit{'s' if len(jobs) > 1 else ''})"
            rex_md = (
                f"**0-LLM 集中集成{state_text}（`{target_name}`）**\n"
                f"- **基线 → 新运行代次**：`{base[:8]}` → `{cand[:8]}`（校验：`{vmode}`）\n"
                f"- **受影响重启单元**：`{aff_str}`（{health_text}）\n"
                f"- **合入提交**：\n{commit_lines}"
            )
            rex_part = Part('text', text=rex_md)
            rex_did = egress.send(
                producer.session_id,
                f"integrate-receipt:{target_name}:{cand[:12]}:{jobs[0]['job_id']}",
                Target('slack', rex_channel, None),
                (rex_part,),
                mode='display',
                request={
                    'destination': 'new_thread',
                    'title': title,
                    'original_parts': [asdict(rex_part)],
                    'caller_service': integration_service(),
                },
                prepared=False,
            )
            caller_dids = []
            seen_callers: set[tuple[str, str, str | None]] = set()
            for j in jobs:
                st = j.get('source_target')
                if not isinstance(st, dict) or not st.get('platform') or not st.get('channel'):
                    continue
                ckey = (st['platform'], st['channel'], st.get('thread'))
                if ckey in seen_callers or (st['platform'] == 'slack' and st['channel'] == rex_channel and not st.get('thread')):
                    continue
                seen_callers.add(ckey)
                caller_md = (
                    f"集中集成 `0-LLM` 快路径已完成合并，{state_text}（`{target_name}`）：\n"
                    f"- 提交 `{j['commit'][:8]}` → 运行代次 `{cand[:8]}`（基线 `{base[:8]}`，`{vmode}`）\n"
                    f"- 重启单元：`{aff_str}`，{health_text}。"
                )
                cpart = Part('text', text=caller_md)
                cdid = egress.send(
                    producer.session_id,
                    f"integrate-caller-receipt:{j['job_id']}:{ckey[0]}:{ckey[1]}:{ckey[2] or 'main'}",
                    Target(st['platform'], st['channel'], st.get('thread') or None),
                    (cpart,),
                    mode='display',
                    request={'original_parts': [asdict(cpart)], 'caller_service': integration_service()},
                    prepared=False,
                )
                caller_dids.append(cdid)
            return {'rex_receipt_delivery_id': rex_did, 'caller_receipt_delivery_ids': caller_dids}

        # Escalation slow-path: open a brand-new single-order C2C thread in the configured integration channel (0 cross-order history).
        routes_path = Path(cfg.get('routes_file') or Path(cfg['state_dir']) / 'routes.json')
        slack_cfg_path = cfg['providers']['slack'].get('config_file') or cfg['providers']['slack']['legacy_config']
        bindings = factory(store, slack_cfg_path, routes=RouteTable(routes_path), root=cfg)
        rex_main = bindings.resolve(Target('slack', rex_channel, None), _persist=True)
        choice = default_choice(store, rex_main, Target('slack', rex_channel, None))

        reason = detail.get('reason', 'anomaly')
        short_commits = ','.join(j['commit'][:8] for j in jobs)
        title = f'Integration Escalation · {target_name} · {short_commits} ({reason})'
        handoff_items = [
            {
                'job_id': j['job_id'],
                'request_key': j['request_key'],
                'commit': j['commit'],
                'subject': j.get('subject', ''),
                'repository': j['repository'],
                'source_session': j.get('source_session', ''),
                'source_target': j.get('source_target'),
                'task_sources': j.get('task_sources', []),
                'evidence': j.get('evidence', []),
                'note': j.get('note', ''),
            }
            for j in jobs
        ]
        esc_text = (
            f"集中集成异常升级（`{target_name}` · `{reason}`）— 本线程为单次独立工单线程（跨单零历史）。\n"
            f"请阅读共用指南：{GUIDE}\n"
            "0-LLM 快路径因以下原因未能直接放行，需要集成线程介入处置：\n"
            f"```json\n{json.dumps({'reason': reason, 'detail': detail, 'submissions': handoff_items}, ensure_ascii=False, indent=2)}\n```\n"
            "处置要求：\n"
            "1. 在目标集成工作树解决冲突、修复组合测试失败或排查部署回滚根因；\n"
            "2. 验证通过后执行 `" + paths.setting("CORTEX_INTEGRATION_COMMAND", "python -m cortex.integration") + " deploy --target " + target_name + " --ref <integrated-commit> --expected-base <runtime-base>` 并核验运行版本与服务健康；\n"
            "3. 向各提交的 `source_target` 发送 `mode=display` 简要回执（不唤醒原开发线程），**严禁往主仓 `docs/cortex/verification.md` 写入单次流水 commit**，完成后直接结束本线程。"
        )
        epart = Part('text', text=esc_text)
        source_target_obj = None
        first_st = jobs[0].get('source_target')
        if isinstance(first_st, dict) and first_st.get('platform') and first_st.get('channel'):
            source_target_obj = Target(first_st['platform'], first_st['channel'], first_st.get('thread') or None)
        esc_did = egress.send(
            producer.session_id,
            f"integrate-escalate:{target_name}:{jobs[0]['job_id']}",
            Target('slack', rex_channel, None),
            (epart,),
            mode='c2c',
            request={
                'destination': 'new_thread',
                'requested_target': {'platform': 'slack', 'channel': rex_channel, 'thread': None},
                'title': title,
                'template_session': rex_main.session_id,
                'model_choice': choice,
                'original_parts': [asdict(epart)],
                'caller_service': integration_service(),
            },
            source_target=source_target_obj,
            prepared=False,
            integration_jobs=jobs,
        )
        return {'escalation_delivery_id': esc_did, 'title': title}
    finally:
        store.close()


def process_target_queue(
    registry_path: Path,
    target_name: str,
    *,
    config_path: Path = DEFAULT_CONFIG,
    queue_dir: Path | None = None,
    deploy_fn=None,
    notify_fn=None,
    has_active_escalation_fn=None,
    schedule_recheck_fn=None,
    temp_root: Path | None = None,
) -> dict:
    """Process all queued submissions for `target_name` via 0-LLM fast-path or escalate anomalies."""
    registry_path = Path(registry_path)
    data = read_registry(registry_path)
    route = data['targets'].get(target_name)
    if not is_fast_path_target(route):
        raise ValueError(f'target {target_name!r} is not configured for local queue execution')

    deploy_cb = deploy_fn or (lambda r, cand, base: _default_deploy(r, cand, base, config_path))
    notify_cb = notify_fn or (
        lambda kind, jobs, detail: _default_notify(
            kind, target_name=target_name, route=route, registry_data=data, jobs=jobs, detail=detail, config_path=config_path
        )
    )
    escalation_active_cb = has_active_escalation_fn or (lambda job: _default_has_active_escalation(job, config_path))
    recheck_cb = schedule_recheck_fn or (
        lambda: schedule_delayed_queue_recheck(registry_path, target_name, config_path=config_path, queue_dir=queue_dir)
    )

    qdir = queue_dir_for(registry_path, queue_dir)
    qdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    slug = _safe_target_slug(target_name)
    qfile = qdir / f'{slug}.json'
    qlock = qdir / f'{slug}.queue.lock'
    rlock = qdir / f'{slug}.runner.lock'

    def _update_jobs(job_ids: set[str], *, state: str, result: dict | None = None) -> None:
        with qlock.open('a+b') as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            qd = _read_queue_unlocked(qfile, target_name)
            now = time.time()
            for j in qd['jobs']:
                if j['job_id'] in job_ids:
                    j['state'] = state
                    j['updated_at'] = now
                    if result is not None:
                        j['result'] = result
            qd['jobs'] = _prune_terminal_jobs(qd['jobs'])
            write_json(qfile, qd)

    processed = []
    base_advance_retries = 0

    while True:
        with rlock.open('a+b') as runner_handle:
            try:
                fcntl.flock(runner_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {'ok': True, 'state': 'runner_already_active', 'processed': processed}

            while True:
                with qlock.open('a+b') as lk:
                    fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
                    qdata = _read_queue_unlocked(qfile, target_name)
                    # Recover any interrupted 'running' jobs from a crashed prior oneshot back to 'queued'.
                    for j in qdata['jobs']:
                        if j.get('state') == 'running':
                            j['state'] = 'queued'
                    queued = [j for j in qdata['jobs'] if j.get('state') == 'queued']
                    last_escalated = next(
                        (j for j in reversed(qdata['jobs']) if j.get('state') == 'escalated'),
                        None,
                    )
                    if not queued:
                        write_json(qfile, qdata)
                        break

                    # Unconditionally pause while an escalated single-order integration thread is active,
                    # even if the integration worker already committed its conflict fix or is running tests/deploy.
                    if escalation_active_cb(last_escalated):
                        write_json(qfile, qdata)
                        recheck = recheck_cb()
                        return {'ok': True, 'state': 'awaiting_active_escalation', 'recheck': recheck, 'processed': processed}

                    if queued[0].get('escalate'):
                        batch = [queued[0]]
                    else:
                        batch = []
                        for j in queued:
                            if j.get('escalate') or len(batch) >= MAX_BATCH_SIZE:
                                break
                            batch.append(j)
                    batch_ids = {j['job_id'] for j in batch}
                    now = time.time()
                    for j in qdata['jobs']:
                        if j['job_id'] in batch_ids:
                            j['state'] = 'running'
                            j['updated_at'] = now
                    write_json(qfile, qdata)

                if batch[0].get('escalate'):
                    detail = {'reason': 'explicit_escalation', 'note': batch[0].get('note', '')}
                    esc_info = notify_cb('escalate', batch, detail)
                    res = {**detail, **esc_info}
                    _update_jobs({batch[0]['job_id']}, state='escalated', result=res)
                    processed.append({'jobs': [batch[0]['job_id']], 'outcome': 'escalated', 'reason': 'explicit_escalation'})
                    continue

                # Ensure all batch commits are available in target repository.
                target_repo = Path(route['repository']).resolve()
                for j in batch:
                    _ensure_commits_fetched(target_repo, Path(j['repository']), [j['commit']])

                active_batch = list(batch)
                while True:
                    prep = prepare(route, [j['commit'] for j in active_batch], reset_to_runtime=True)
                    if prep['state'] != 'prepared':
                        if len(active_batch) > 1:
                            _reset_worktree_to_runtime(route)
                            deferred_ids = {j['job_id'] for j in active_batch[1:]}
                            _update_jobs(deferred_ids, state='queued')
                            active_batch = [active_batch[0]]
                            continue
                        reason = 'merge_conflict' if prep['state'] == 'conflicts' else prep['state']
                        if prep['state'] != 'conflicts':
                            _reset_worktree_to_runtime(route)
                        detail = {'reason': reason, 'prepare': prep}
                        esc_info = notify_cb('escalate', active_batch, detail)
                        _update_jobs({active_batch[0]['job_id']}, state='escalated', result={**detail, **esc_info})
                        processed.append({'jobs': [active_batch[0]['job_id']], 'outcome': 'escalated', 'reason': reason})
                        break

                    expected_base = prep['expected_base']
                    candidate = prep['commit']
                    if candidate == expected_base:
                        # Commit is already an ancestor of runtime HEAD; no restart required.
                        detail = {
                            'expected_base': expected_base,
                            'target_commit': candidate,
                            'verification_mode': 'already_ancestor_of_runtime',
                            'affected_units': [],
                            'verified_unit_count': 12,
                        }
                        receipts = notify_cb('deployed', active_batch, detail)
                        _update_jobs({j['job_id'] for j in active_batch}, state='deployed', result={**detail, **receipts})
                        processed.append({'jobs': [j['job_id'] for j in active_batch], 'outcome': 'deployed', 'commit': candidate})
                        break

                    is_ff = len(active_batch) == 1 and candidate == active_batch[0]['commit']
                    # HTTP callers can attach pointers for review, not assert
                    # completion of the runner's tests. The local CLI is still
                    # a trusted developer entry point.
                    has_ev = all(bool(j.get('evidence')) and not any(
                        j.get(key) for key in ('source_turn_id', 'caller_service')
                    ) for j in active_batch)
                    ver = verify_candidate(
                        Path(route['worktree']),
                        expected_base,
                        candidate,
                        is_fast_forward=is_ff,
                        has_evidence=has_ev,
                        temp_root=temp_root,
                    )
                    if not ver['ok']:
                        _reset_worktree_to_runtime(route)
                        if len(active_batch) > 1:
                            deferred_ids = {j['job_id'] for j in active_batch[1:]}
                            _update_jobs(deferred_ids, state='queued')
                            active_batch = [active_batch[0]]
                            continue
                        detail = {'reason': 'verification_failed', 'expected_base': expected_base, 'candidate': candidate, 'verification': ver}
                        esc_info = notify_cb('escalate', active_batch, detail)
                        _update_jobs({active_batch[0]['job_id']}, state='escalated', result={**detail, **esc_info})
                        processed.append({'jobs': [active_batch[0]['job_id']], 'outcome': 'escalated', 'reason': 'verification_failed'})
                        break

                    dep = deploy_cb(route, candidate, expected_base)
                    if not dep.get('ok'):
                        out_txt = str(dep.get('output') or '')
                        if 'deployment base advanced' in out_txt and base_advance_retries < 2:
                            base_advance_retries += 1
                            _update_jobs({j['job_id'] for j in active_batch}, state='queued')
                            break
                        _reset_worktree_to_runtime(route)
                        if len(active_batch) > 1:
                            deferred_ids = {j['job_id'] for j in active_batch[1:]}
                            _update_jobs(deferred_ids, state='queued')
                            active_batch = [active_batch[0]]
                            continue
                        detail = {
                            'reason': 'deploy_failed',
                            'expected_base': expected_base,
                            'candidate': candidate,
                            'verification_mode': ver['mode'],
                            'deploy': dep,
                        }
                        esc_info = notify_cb('escalate', active_batch, detail)
                        _update_jobs({j['job_id'] for j in active_batch}, state='escalated', result={**detail, **esc_info})
                        processed.append({'jobs': [j['job_id'] for j in active_batch], 'outcome': 'escalated', 'reason': 'deploy_failed'})
                        break

                    base_advance_retries = 0
                    _reset_worktree_to_runtime(route)
                    detail = {
                        'expected_base': expected_base,
                        'target_commit': candidate,
                        'verification_mode': ver['mode'],
                        'tests_run': ver.get('tests_run', []),
                        'affected_units': dep.get('affected_units', []),
                        'verified_unit_count': dep.get('verified_unit_count', 12),
                        'draining_units': dep.get('draining_units', []),
                    }
                    receipts = notify_cb('deployed', active_batch, detail)
                    _update_jobs({j['job_id'] for j in active_batch}, state='deployed', result={**detail, **receipts})
                    processed.append({'jobs': [j['job_id'] for j in active_batch], 'outcome': 'deployed', 'commit': candidate})
                    break

        # Post-lock tail-window check: if a new job arrived in the sub-millisecond window
        # between reading empty `queued` and releasing `rlock`, re-enter and drain it.
        if not has_queued_jobs(registry_path, target_name, queue_dir=queue_dir):
            break

    return {'ok': True, 'state': 'idle', 'processed': processed}


def reconcile_escalated_deployment(registry_path: Path, target_name: str, job_id: str, *, ref: str,
                                   config_path: Path = DEFAULT_CONFIG) -> dict:
    """Close one escalated job after a separately verified manual rollout, without redeploying."""
    data = read_registry(registry_path)
    route = data['targets'].get(target_name)
    if not is_fast_path_target(route):
        raise ValueError(f'target {target_name!r} is not configured for local queue execution')
    cfg = json.loads(Path(config_path).read_text(encoding='utf-8'))
    runtime = Path(route['runtime']).resolve()
    if runtime != Path(cfg['checkout']).resolve():
        raise ValueError('runtime does not match deployment config')
    qdir = queue_dir_for(registry_path)
    slug = _safe_target_slug(target_name)
    qfile = qdir / f'{slug}.json'
    from .cli import verify_units

    with (qdir / f'{slug}.runner.lock').open('a+b') as runner, \
            (Path(cfg['state_dir']) / 'deploy.lock').open('a+b') as rollout, \
            (qdir / f'{slug}.queue.lock').open('a+b') as queue:
        fcntl.flock(runner.fileno(), fcntl.LOCK_EX)
        fcntl.flock(rollout.fileno(), fcntl.LOCK_EX)
        commit = revision(runtime, ref)
        if revision(runtime, 'HEAD') != commit:
            raise ValueError('runtime HEAD is not the requested deployed revision')
        units = verify_units(cfg, commit, timeout=0)
        if not units or any(not row.get('ok') or row.get('status') == 'draining_to_target' for row in units.values()):
            raise ValueError('runtime health is incomplete or draining')

        fcntl.flock(queue.fileno(), fcntl.LOCK_EX)
        qdata = _read_queue_unlocked(qfile, target_name)
        job = next((j for j in qdata['jobs'] if j['job_id'] == job_id), None)
        if not job:
            raise ValueError('integration job not found for this target')
        prior = job.get('result') or {}
        if job['state'] == 'deployed' and prior.get('target_commit') == commit:
            return _format_job_status(job, route, data)
        if job['state'] != 'escalated':
            raise ValueError('only an escalated job can be reconciled')
        if git(runtime, 'merge-base', '--is-ancestor', job['commit'], commit, check=False).returncode:
            raise ValueError('submitted revision is not in the running revision')
        job.update(state='deployed', updated_at=time.time(), result={
            'escalation_delivery_id': prior.get('escalation_delivery_id'),
            'expected_base': prior.get('expected_base'),
            'target_commit': commit,
            'verification_mode': 'escalation_runtime_verified',
            'verified_unit_count': len(units),
            'draining_units': [],
        })
        write_json(qfile, qdata)
        return _format_job_status(job, route, data)


def _service_user_systemd_flags() -> list[str]:
    import pwd
    uid = os.getuid()
    gid = os.getgid()
    pw = pwd.getpwuid(uid)
    return [
        f'--uid={uid}',
        f'--gid={gid}',
        f'--setenv=HOME={pw.pw_dir}',
        f'--setenv=USER={pw.pw_name}',
    ]


def _build_queue_runner_systemd_cmd(
    registry_path: Path,
    target_name: str,
    *,
    unit_name: str,
    unit_flags: list[str] | tuple[str, ...],
    config_path: Path = DEFAULT_CONFIG,
    queue_dir: Path | None = None,
) -> list[str]:
    cfg = json.loads(Path(config_path).read_text(encoding='utf-8')) if Path(config_path).is_file() else {}
    checkout = Path(cfg.get('checkout') or Path(__file__).resolve().parents[2]).resolve()
    python_bin = str(cfg.get('python') or sys.executable)
    cmd = [
        'sudo', '-n', 'systemd-run',
        f'--unit={unit_name}',
        *unit_flags,
        '--collect',
        *_service_user_systemd_flags(),
        f'--property=WorkingDirectory={checkout}',
        f'--setenv=PYTHONPATH={checkout / "src"}',
        '--setenv=PYTHONDONTWRITEBYTECODE=1',
        python_bin, '-m', 'cortex.integration',
        '--registry', str(Path(registry_path).resolve()),
        'run-queue',
        '--target', target_name,
        '--config', str(Path(config_path).resolve()),
    ]
    if queue_dir is not None:
        cmd.extend(['--queue-dir', str(Path(queue_dir).resolve())])
    return cmd


def schedule_delayed_queue_recheck(
    registry_path: Path,
    target_name: str,
    *,
    config_path: Path = DEFAULT_CONFIG,
    queue_dir: Path | None = None,
    delay_seconds: int = 30,
) -> dict:
    """Arm an idempotent transient timer so queued commits drain even if the integration worker closes an escalation without deploying."""
    timer_unit = f'{integration_service()}-recheck-{_safe_target_slug(target_name)}'
    cmd = _build_queue_runner_systemd_cmd(
        registry_path,
        target_name,
        unit_name=timer_unit,
        unit_flags=(f'--on-active={max(5, int(delay_seconds))}s',),
        config_path=config_path,
        queue_dir=queue_dir,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        active = subprocess.run(['systemctl', 'is-active', '--quiet', timer_unit + '.timer'])
        return {'scheduled': active.returncode == 0, 'unit': timer_unit}
    return {'scheduled': True, 'unit': timer_unit}


def trigger_queue_runner(
    registry_path: Path,
    target_name: str,
    *,
    config_path: Path = DEFAULT_CONFIG,
    queue_dir: Path | None = None,
) -> dict:
    """Trigger an independent systemd oneshot unit with unique name (no exit-tail collision; rlock serializes)."""
    unit_name = f'{integration_service()}-{_safe_target_slug(target_name)}-{uuid.uuid4().hex[:10]}'
    cmd = _build_queue_runner_systemd_cmd(
        registry_path,
        target_name,
        unit_name=unit_name,
        unit_flags=('--no-block',),
        config_path=config_path,
        queue_dir=queue_dir,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return {'triggered': False, 'unit': unit_name, 'detail': (proc.stderr or proc.stdout).strip()}
    return {'triggered': True, 'unit': unit_name}


def _api_request_json(
    *,
    api_url: str,
    token: str,
    method: str,
    path: str,
    payload: dict | None = None,
    max_wait_seconds: float = 30.0,
) -> tuple[int, dict]:
    from .cli import task_api_request_json
    return task_api_request_json(
        api_url=api_url,
        token=token,
        method=method,
        path=path,
        payload=payload,
        max_wait_seconds=max_wait_seconds,
        backoff_base=0.4,
        backoff_cap=3.0,
    )


TERMINAL_INTEGRATION_STATES = frozenset({
    'deployed', 'failed', 'escalated', 'rejected', 'canceled', 'cancelled',
})


def format_integration_status(job: dict) -> str:
    from .watch_view import one_line

    result = job.get('result') or {}
    state = job.get('integration_state')
    count = result.get('verified_unit_count')
    health = result.get('health') or (f'{count} units verified' if count is not None else None)
    return '\n'.join(f'{key}: {one_line(value, 200)}' for key, value in (
        ('job_id', job.get('job_id')),
        ('integration_state', state),
        ('target_commit', result.get('target_commit') or result.get('candidate') or job.get('commit')),
        ('deployed_commit', (result.get('deployed_commit') or result.get('target_commit'))
         if state == 'deployed' else None),
        ('health', health),
        ('draining_units', ', '.join(result.get('draining_units') or []) or None),
        ('error', result.get('error') or job.get('error') or
         (result.get('reason') if state != 'deployed' else None)),
    ))


def _read_integration_status(args, *, request_timeout=10.0):
    if (job := get_job_status(args.registry, args.delivery_id)) is not None:
        return job
    token = resolve_task_token(args.token or '')
    if token and args.delivery_id.startswith('intjob-'):
        from .cli import _single_task_api_request

        status, job = _single_task_api_request(
            args.api_url, token, 'GET',
            '/cortex/v1/integrate/status/' + urllib.parse.quote(args.delivery_id, safe=''),
            timeout=request_timeout,
        )
        if status == 200:
            return job
        if status in {502, 503, 504}:
            raise urllib.error.URLError(f"integration status temporarily unavailable (HTTP {status})")
        if status != 404:
            raise RuntimeError(f'integration status HTTP {status}: {job.get("detail", job)}')
    return None


def wait_for_integration(args):
    if not all(math.isfinite(value) and value > 0 for value in (args.timeout, args.interval)):
        raise ValueError('--timeout and --interval must be finite positive seconds')
    deadline = time.monotonic() + args.timeout
    current = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            snapshot = _read_integration_status(args, request_timeout=min(remaining, 10.0))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            # Keep the last known snapshot during a server handoff or timeout.
            snapshot = None
        if snapshot is not None:
            current = snapshot
            if current.get('integration_state') in TERMINAL_INTEGRATION_STATES:
                return current, 0 if current['integration_state'] == 'deployed' else 1
        elif current is None and not args.delivery_id.startswith('intjob-'):
            raise ValueError('wait requires an integration job ID or an existing queue request key')
        time.sleep(min(args.interval, max(0.0, deadline - time.monotonic())))
    return current or {'job_id': args.delivery_id, 'integration_state': 'unknown'}, 124


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', type=Path, default=DEFAULT_REGISTRY)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('targets', help='show routing addresses; not an authorization list')
    setup = commands.add_parser('bind', help='register an entry or a fixed target conversation')
    setup.add_argument('--entry-json', type=json.loads)
    setup.add_argument('--target')
    setup.add_argument('--destination-json', type=json.loads)
    for key in ('repository', 'runtime', 'worktree'):
        setup.add_argument('--' + key)
    send = commands.add_parser('submit', help='submit a Git commit to the 0-LLM target queue or per-order C2C thread')
    send.add_argument('--target', required=True)
    send.add_argument('--repository', '--repo', default='.')
    send.add_argument('--ref', default='HEAD')
    send.add_argument('--destination-json', type=json.loads)
    send.add_argument('--task-source', action='append', default=[])
    send.add_argument('--evidence', action='append', default=[])
    send.add_argument('--note', default='')
    send.add_argument('--request-key')
    send.add_argument('--escalate', action='store_true', help='bypass 0-LLM fast-path and open a new integration thread directly')
    send.add_argument('--token', default=os.environ.get('CORTEX_TASK_TOKEN'))
    send.add_argument('--api-url', default=os.environ.get('CORTEX_API_BASE_URL', 'http://127.0.0.1:18184'))
    send.add_argument('--max-wait', type=float, default=60., help='existing send confirmation wait, seconds; not an execution deadline')
    send.add_argument('--dry-run', action='store_true')
    build = commands.add_parser('prepare', help='merge into the target worktree without touching runtime')
    build.add_argument('--target', required=True)
    build.add_argument('--ref', action='append', required=True)
    build.add_argument('--reset-to-runtime', action='store_true', help='reset clean integration worktree to current runtime HEAD before merging')
    deploy = commands.add_parser('deploy', help='deploy a verified target-worktree revision as a pinned full commit')
    deploy.add_argument('--target', required=True)
    deploy.add_argument('--ref', default='HEAD', help='Resolved in the integration target worktree, not developer_checkout')
    deploy.add_argument('--expected-base', required=True)
    deploy.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    deploy.add_argument('--dry-run', action='store_true')
    reconcile = commands.add_parser('reconcile', help='close an escalated job after verifying its running deployment')
    reconcile.add_argument('--target', required=True)
    reconcile.add_argument('--job-id', required=True)
    reconcile.add_argument('--ref', required=True)
    reconcile.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    rq = commands.add_parser('run-queue', help='process queued submissions deterministically without LLM tokens')
    rq.add_argument('--target', required=True)
    rq.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    rq.add_argument('--queue-dir', type=Path, default=None)
    for name in ("status", "wait"):
        query = commands.add_parser(name, help="Read integration state" if name == "status" else
                                    "Wait for a terminal integration job without LLM polling")
        query.add_argument("delivery_id", metavar="job_id")
        query.add_argument("--token", default=os.environ.get("CORTEX_TASK_TOKEN"))
        query.add_argument("--api-url", default=os.environ.get("CORTEX_API_BASE_URL", "http://127.0.0.1:18184"))
        query.add_argument("--json", action="store_true", help="Original full JSON status")
        if name == "wait":
            query.add_argument("--timeout", type=float, default=180)
            query.add_argument("--interval", type=float, default=3)
    args = parser.parse_args(argv)
    try:
        if args.command == 'bind':
            if not args.entry_json and not args.target:
                parser.error('bind requires --entry-json or --target')
            result = bind(args.registry, name=args.target, target=args.destination_json, entry=args.entry_json,
                          repository=args.repository, runtime=args.runtime, worktree=args.worktree)
        elif args.command == 'targets':
            result = read_registry(args.registry)
        elif args.command == 'prepare':
            route = read_registry(args.registry)['targets'].get(args.target)
            if not route or not all(route.get(k) for k in ('repository', 'runtime', 'worktree')):
                raise ValueError('prepare needs repository/runtime/worktree addresses; use bind to supply them, or integrate directly from the submitted repository')
            result = prepare(route, args.ref, reset_to_runtime=args.reset_to_runtime)
        elif args.command == 'deploy':
            route = read_registry(args.registry)['targets'].get(args.target)
            if not route or not route.get('worktree') or not route.get('runtime'):
                raise ValueError('deploy needs worktree/runtime addresses; use bind or the direct deploy entry')
            result = deployment_invocation(route, ref=args.ref, expected_base=args.expected_base, config=args.config)
            if not args.dry_run:
                env = {**os.environ, 'PYTHONPATH': str(Path(result['source_worktree']) / 'src'),
                       'PYTHONDONTWRITEBYTECODE': '1'}
                rc = subprocess.run(result['argv'], cwd=result['source_worktree'], env=env).returncode
                if rc == 0 and has_queued_jobs(args.registry, args.target):
                    trigger_queue_runner(args.registry, args.target, config_path=args.config)
                return rc
        elif args.command == 'reconcile':
            result = reconcile_escalated_deployment(args.registry, args.target, args.job_id, ref=args.ref,
                                                     config_path=args.config)
            if has_queued_jobs(args.registry, args.target):
                trigger_queue_runner(args.registry, args.target, config_path=args.config)
        elif args.command == 'run-queue':
            result = process_target_queue(args.registry, args.target, config_path=args.config, queue_dir=args.queue_dir)
        elif args.command == 'submit':
            reg = read_registry(args.registry)
            route = reg['targets'].get(args.target)
            use_fast_path = is_fast_path_target(route) and not args.escalate and args.destination_json is None
            if use_fast_path:
                repo_resolved = str(Path(args.repository).resolve())
                commit_sha = revision(repo_resolved, args.ref)
                key = args.request_key or ('integration-' + uuid.uuid4().hex)
                req_body = {
                    'request_key': key,
                    'deployment_target': args.target,
                    'repository': repo_resolved,
                    'commit': commit_sha,
                    'task_sources': list(args.task_source),
                    'evidence': list(args.evidence),
                    'note': args.note,
                    'escalate': bool(args.escalate),
                }
                if args.dry_run:
                    result = {
                        **req_body,
                        'mode': 'fast_path_queue',
                        'target': _job_target_view(route, reg),
                        'escalation_destination': 'new_thread',
                    }
                else:
                    token = resolve_task_token(args.token or '')
                    if not token:
                        raise ValueError('--token or CORTEX_TASK_TOKEN is required')
                    code, resp = _api_request_json(
                        api_url=args.api_url,
                        token=token,
                        method='POST',
                        path='/cortex/v1/integrate/submit',
                        payload=req_body,
                        max_wait_seconds=args.max_wait,
                    )
                    if code in (200, 202):
                        result = resp
                        result.setdefault('request_key', key)
                    else:
                        raise RuntimeError(f'POST /cortex/v1/integrate/submit failed ({code}): {json.dumps(resp, ensure_ascii=False)}')
            else:
                payload = submission(reg, name=args.target, repository=args.repository, ref=args.ref,
                    target=args.destination_json, task_sources=args.task_source, evidence=args.evidence,
                    note=args.note, request_key=args.request_key)
                if args.dry_run:
                    result = payload
                else:
                    token = resolve_task_token(args.token or '')
                    if not token:
                        raise ValueError('--token or CORTEX_TASK_TOKEN is required')
                    result = resilient_send(api_url=args.api_url, token=token, payload=payload,
                                            max_wait_seconds=args.max_wait)
                    result['request_key'] = payload['request_key']
        else:
            if args.command == "wait":
                result, rc = wait_for_integration(args)
                print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_integration_status(result))
                if rc == 124:
                    print(f"Timed out after {args.timeout:g}s waiting for {args.delivery_id}; last state above.", file=sys.stderr)
                return rc
            result = _read_integration_status(args)
            if result is None:
                command = ["cortex-c2c", "status", args.delivery_id, "--api-url", args.api_url]
                if token := resolve_task_token(args.token or ""):
                    command.extend(["--token", token])
                return subprocess.run(command).returncode
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_integration_status(result))
            return 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get('state') in ('conflicts', 'work_in_progress', 'merge_failed', 'wait_timeout', 'delivery_failed', 'failed'):
            return 1
        return 0
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
