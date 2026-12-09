from __future__ import annotations

from .deployment import setting

PROJECT_ENTRY = setting("project_entry")

import argparse
from datetime import datetime
import json
import re
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

TZ_SH = ZoneInfo(setting("timezone"))
PROJECT = setting("document_project")
LABEL = setting("document_label")
HEAD_KEY = setting("document_head_key")
REQUEST_PREFIX = setting("document_request_prefix")
from importlib import import_module

# The project owns its deterministic hygiene implementation and workspace binding.
_host = import_module(setting("document_runtime_module"))
CORE, DB, WORKSPACE = _host.CORE, _host.DB, _host.WORKSPACE
atomic_write, git = _host.atomic_write, _host.git
run_hygiene = import_module(setting("document_hygiene_module")).run_hygiene

from .incremental import (  # noqa: E402
    determine_dream_mode,
    has_unfrozen_deferred_verdicts,
    prune_unfrozen_deferred_verdicts,
)
from .project_evidence import git as read_git
from .intentions import prompt_lines as intention_prompt_lines
from .workbench import add_page_args, text_page, tsv_page
from .packaging import build_incremental_package, observation_path, project_summary, write_observation_pack  # noqa: E402
from .scheduled_runtime import (  # noqa: E402
    collect_pain_and_entropy,
    collect_session_deltas,
    dispatch_dreaming_turn,
    dreaming_quota_gate,
    read_slack_channel_visibility,
    record_daily_run,
    save_dream_report,
    skip_dreaming_for_quota,
)

DEFAULT_DREAMING_TARGET = setting("document_target")


def _dispatch_document_thread_turn(
    *,
    request_key: str,
    prompt: str,
    target_cfg: dict,
    title: str,
    wait_seconds: float = 10.0,
) -> dict:
    """Use the shared per-run new_thread dispatcher; the project keeps its configured thread model."""
    res = dispatch_dreaming_turn(
        request_key=request_key,
        prompt=prompt,
        thread_ts=None,
        new_thread_title=title,
        channel_id=target_cfg["channel_id"],
        desired_model=target_cfg["model"],
        wait_seconds=wait_seconds,
    )
    return {**res, "ok": res["delivery_state"] in ("delivered", "sending", "queued")}


def _now_sh() -> datetime:
    return datetime.now(TZ_SH)


def _state_path(ws: Path) -> Path:
    return ws / setting("document_state_path")


def _load_state(ws: Path) -> dict:
    path = _state_path(ws)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _record(ws: Path, state: dict) -> None:
    atomic_write(_state_path(ws), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _load_dreaming_target(core: Path) -> dict:
    cfg = core / setting("document_target_file")
    custom = json.loads(cfg.read_text(encoding="utf-8")) if cfg.is_file() else {}
    return {**DEFAULT_DREAMING_TARGET, **custom, "fallback": "off"}


def _collect_entropy_summary(ws: Path, core: Path, since_rev: str | None) -> dict | None:
    try:
        prefixes = [str(ws), str(core), setting("document_workspace_prefix")]
        return collect_pain_and_entropy(
            PROJECT,
            core,
            since_rev=since_rev,
            path_prefixes=prefixes,
            workspace_hint=PROJECT,
            skip_twins=True,
        )
    except Exception:
        return None


def _collect_cross_thread_digest(ws: Path, core: Path) -> dict | None:
    try:
        cp = subprocess.run([str(core / setting("document_digest_cli")), "--workspace", str(ws),
                             "collect", "--hours", "24", "--compact"],
                            capture_output=True, text=True, timeout=25, check=True)
        return json.loads(cp.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _build_dreaming_prompt(day: str, summary: dict, target: dict, *, inc_pkg: dict,
                           obs_path: Path, dry_run: bool = False) -> str:
    mode = inc_pkg.get("mode", "delta")
    return "\n".join([
        f"**{LABEL} Tier B · 决议补漏与增量反熵 · {day} · {mode}**",
        f"沿用授权 {target['authority_source']}；固定 {target['model']}，fallback=off。",
        f"- HEAD：{summary.get('last_dreamed_head') or 'init'}..{summary.get(HEAD_KEY) or '-'}；"
        f"Tier A：{summary.get('hygiene_file')}（ok={summary.get('hygiene_ok')}）。",
        *intention_prompt_lines(summary, hygiene=True),
        *project_summary(inc_pkg, obs_path, dry_run=dry_run),
        f"- 核对 {PROJECT_ENTRY} obs --file {obs_path} --section cross-thread 中 owner 确认的未落盘决议。",
        f"- {setting('document_entry')} doc-slice --file {obs_path} --doc state|decisions：先看节索引，再用 --section 或 --match 点读。",
        "- 决议归档回链或长文重组需独立验证时按既有文档项目 Stage 2 路由切线。",

    ])


def _session_deltas(since: float, until: float) -> dict:
    return {"since_ts": since, **collect_session_deltas(
        mode="project", project=PROJECT, since_ts=since, now=until,
        slack_visibility=read_slack_channel_visibility(),
    )}


def tick_dispatch(ws: Path, *, core: Path = CORE, db: Path = DB, force: bool = False,
                  dry_run: bool = False, wait_seconds: float = 25, mode_override: str | None = None) -> dict:
    if not dry_run and core.resolve() != (ws / setting("document_checkout_name")).resolve():
        return {"ok": False, "dispatched": False, "llm_result": "noncanonical_checkout"}
    hygiene = run_hygiene(ws, core, db, dry_run=dry_run)
    intentions = ({key: hygiene[key] for key in ("intentions_doc", "intention_alerts", "intention_signals")
                   if key in hygiene} if hygiene.get("intentions_doc") else {})
    target = _load_dreaming_target(core)
    now = _now_sh()
    day = now.date().isoformat()
    mode = determine_dream_mode(now, mode_override=mode_override)
    state = _load_state(ws)
    head = git(core, "rev-parse", "HEAD")
    head.check_returncode()
    head_sha = head.stdout.strip()
    base = {"hygiene_ok": hygiene["ok"], HEAD_KEY: head_sha, "dreaming_target": target, "mode": mode}
    gate = dreaming_quota_gate(target["model"], harness=target.get("backend", "agy"))
    key = f"{REQUEST_PREFIX}:{day}"
    if not dry_run and not force and state.get("last_request_key") == key:
        return {**base, "ok": hygiene["ok"], "dispatched": False, "llm_result": "already_dispatched_today"}

    def finish(result: str, extra: dict) -> dict:
        state.update(last_checked_at=now.isoformat(timespec="seconds"), last_tick_result=result,
                     hygiene_ok=hygiene["ok"], llm_result=result)
        if not dry_run:
            _record(ws, state)
        return {**extra, **base, "llm_result": result, "ok": hygiene["ok"] and extra.get("ok", True)}

    if not gate.get("allowed", True):
        skipped = skip_dreaming_for_quota(
            gate, project_key=PROJECT, label=LABEL, model=target["model"],
            thread_ts=None, day=day, catchup_service=setting("document_catchup_service"), dry_run=dry_run,
        )
        if dry_run and ws.resolve() == WORKSPACE.resolve():
            since = state.get("last_session_cursor_ts", now.timestamp() - 86400)
            preview = _session_deltas(since, now.timestamp())
            skipped["session_delta_count"] = preview["total_count"]
            skipped["max_ts"] = preview["max_ts"]
        return finish(f"skipped_quota:{gate.get('blocked_by')}", {"dispatched": False, "thread_mode": "per_run", **skipped})

    warnings = hygiene.get("lint", {}).get("warnings", {})
    since = state.get("last_session_cursor_ts", now.timestamp() - 86400)
    window = _session_deltas(since, now.timestamp())
    base["session_delta_count"] = window["total_count"]
    base["max_ts"] = window["max_ts"]
    wt_cp = git(core, "worktree", "list", "--porcelain")
    active_wts = [
        ln.split(" ", 1)[1].strip()
        for ln in (wt_cp.stdout.splitlines() if getattr(wt_cp, "returncode", 0) == 0 else [])
        if ln.startswith("worktree ") and Path(ln.split(" ", 1)[1].strip()).resolve() != core.resolve()
    ]
    has_unfrozen = has_unfrozen_deferred_verdicts(PROJECT, active_wts)
    has_doc_work = (not hygiene["ok"] or bool(warnings.get("stale_specs")) or bool(window["total_count"])
                    or bool(intentions.get("intention_alerts")))
    has_commit_work = head_sha != state.get("last_dreamed_head")
    if not force and not has_doc_work and not has_commit_work and not has_unfrozen and mode != "weekly_sweep":
        return finish("skipped_idle", {"dispatched": False, "dry_run": dry_run, "thread_mode": "per_run"})

    raw_entropy = _collect_entropy_summary(ws, core, state.get("last_dreamed_head")) or {}
    inc_pkg = build_incremental_package(
        project=PROJECT,
        day=day,
        mode=mode,
        inspect_root=core,
        since_rev=state.get("last_dreamed_head"),
        last_dreamed_at=state.get("last_dreamed_at"),
        raw_pain_and_entropy=raw_entropy,
        active_worktrees=active_wts,
        running_turns=[],
        session_deltas=window,
        pending_marks=[],
        persist_cache=not dry_run,
    )
    if (
        not force
        and not has_doc_work
        and not has_commit_work
        and not has_unfrozen
        and mode == "weekly_sweep"
        and inc_pkg["candidate_counts"]["active"] == 0
    ):
        return finish("skipped_idle", {"dispatched": False, "dry_run": dry_run, "thread_mode": "per_run",
                                       "candidate_counts": inc_pkg["candidate_counts"]})

    title_prefix = target.get("thread_title_prefix") or f"Project Dreaming · {LABEL}"
    thread_title = f"{title_prefix} ({day})" + (f" {now:%H:%M}" if force else "")
    summary = {**base, **intentions, "dreaming_target": f"slack:{target['channel_id']} (per_run new_thread: {thread_title})",
               "last_dreamed_head": state.get("last_dreamed_head"),
               "inspect_root": str(core), "observation_head": head_sha,
               "hygiene_file": str(ws / "data-workspace/dream-hygiene.json"),
               "session_deltas": window,
               "cross_thread_digest_24h": _collect_cross_thread_digest(ws, core),
               "entropy": raw_entropy,
               "incremental": inc_pkg}
    obs_full_bytes = len(json.dumps(summary, ensure_ascii=False).encode("utf-8"))
    req_key = f"{REQUEST_PREFIX}:{day}" if not force else f"{REQUEST_PREFIX}:{day}:{now:%H%M%S}"
    obs_path = observation_path(day, PROJECT, run_key=req_key)
    if not dry_run:
        obs_path = write_observation_pack(day, PROJECT, summary, run_key=req_key)
        summary = json.loads(obs_path.read_text(encoding="utf-8"))
    prompt = _build_dreaming_prompt(day, summary, target, inc_pkg=summary["incremental"], obs_path=obs_path, dry_run=dry_run)
    obs_inline_bytes = len(prompt.encode("utf-8"))
    if dry_run:
        return finish("dry_run", {"dry_run": True, "dispatched": False, "thread_mode": "per_run",
                                  "new_thread_title": thread_title, "model": target["model"],
                                  "fallback_harnesses": [], "request_key": req_key,
                                  "obs_inline_bytes": obs_inline_bytes, "obs_full_bytes": obs_full_bytes,
                                  "candidate_counts": inc_pkg["candidate_counts"],
                                  "ast_cache": inc_pkg["ast_cache"], "prompt": prompt})
    state["dispatched_session_max_ts"] = window["max_ts"]
    _record(ws, state)
    res = _dispatch_document_thread_turn(
        request_key=req_key, prompt=prompt, target_cfg=target, title=thread_title, wait_seconds=wait_seconds,
    )
    state = _load_state(ws)
    thread_ts = res.get("thread_ts")
    thread_url = (
        f"https://app.slack.com/client/{target['team_id']}/{target['channel_id']}/thread/{target['channel_id']}-{thread_ts}"
        if thread_ts
        else None
    )
    state.update(
        thread_mode="per_run",
        thread_ts=thread_ts,
        last_target_session=res.get("target_session"),
        thread_url=thread_url,
        runs_by_day=record_daily_run(
            state.get("runs_by_day"),
            day,
            {
                "mode": mode,
                "thread_ts": thread_ts,
                "target_session": res.get("target_session"),
                "thread_title": thread_title,
                "delivery_id": res["delivery_id"],
                "request_key": req_key,
                "model": target["model"],
                "obs_path": str(obs_path) if obs_path else None,
                "obs_inline_bytes": obs_inline_bytes,
                "obs_full_bytes": obs_full_bytes,
                "delta_candidates_active": inc_pkg["candidate_counts"]["active"],
                "filtered_by_verdict": inc_pkg["candidate_counts"]["filtered_by_verdict"],
                "dispatched_at": now.isoformat(timespec="seconds"),
            },
        ),
        last_dispatch_day=day,
        last_request_key=req_key,
        last_delivery_id=res["delivery_id"],
        last_delivery_state=res["delivery_state"],
    )
    return finish("dispatched", {**res, "thread_mode": "per_run", "thread_url": thread_url,
                                 "obs_inline_bytes": obs_inline_bytes, "obs_full_bytes": obs_full_bytes})


def read_document_slice(args):
    obs = json.loads(args.file.read_text(encoding="utf-8"))
    head = obs.get("observation_head") or obs[HEAD_KEY]
    if not re.fullmatch(r"[0-9a-f]{40,64}", head):
        raise ValueError("Missing immutable document revision")
    relative = {"state": "docs/STATE.md", "decisions": "docs/contracts/DECISIONS.md"}[args.doc]
    text = read_git(CORE, "show", f"{head}:{relative}")
    if args.changes:
        base = obs.get("last_dreamed_head")
        if not base or not re.fullmatch(r"[0-9a-f]{40,64}", base):
            raise ValueError("No previous immutable revision in this run")
        text = read_git(CORE, "diff", "--no-ext-diff", "--no-textconv", base, head, "--", relative)
    elif args.match:
        # Dates and decision IDs already printed by the ledger; line context
        # keeps multiline rows readable, with no rewrite of archival structure.
        lines = text.splitlines()
        wanted = {i for idx, line in enumerate(lines) if args.match in line
                  for i in range(max(0, idx - 1), min(len(lines), idx + 2))}
        text = "\n".join(f"{i + 1}: {lines[i]}" for i in sorted(wanted))
    else:
        headers = list(re.finditer(r"^(#{1,6}) +(.+)$", text, re.M))
        if args.section is None:
            print(tsv_page([(i, m[2]) for i, m in enumerate(headers, 1)], ("section", "heading"),
                           offset=args.offset, budget=args.budget, point_read="doc-slice --section N"))
            return
        if not 1 <= args.section <= len(headers):
            raise ValueError("Unknown section number")
        current = headers[args.section - 1]
        end = next((m.start() for m in headers[args.section:] if len(m[1]) <= len(current[1])), len(text))
        text = text[current.start():end]
    print(f"# Git {head}:{relative}")
    print(text_page(text, args.offset, args.budget))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=f"{LABEL} 双速 Dreaming")
    p.add_argument("--workspace", type=Path, default=WORKSPACE)
    p.add_argument("--db", type=Path, default=DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hygiene", help="0-LLM 清理、索引与 lint")
    h.add_argument("--dry-run", action="store_true")
    t = sub.add_parser("tick", help="先运行 Tier A，再按配额决定是否派发 Tier B")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--force", action="store_true")
    t.add_argument("--mode", choices=("auto", "delta", "weekly_sweep"), default="auto")
    t.add_argument("--wait-seconds", type=float, default=25)
    c = sub.add_parser("mark-complete", help="记录已审读 HEAD 和语义报告")
    c.add_argument("--head")
    c.add_argument("--summary-file", type=Path)
    docs = sub.add_parser("doc-slice")
    docs.add_argument("--file", type=Path, required=True)
    docs.add_argument("--doc", choices=("state", "decisions"), required=True)
    filter_group = docs.add_mutually_exclusive_group()
    filter_group.add_argument("--section", type=int)
    filter_group.add_argument("--match")
    filter_group.add_argument("--changes", action="store_true")
    add_page_args(docs)
    a = p.parse_args(argv)
    if a.cmd == "doc-slice":
        read_document_slice(a)
        return 0
    ws = a.workspace.resolve()
    if a.cmd == "hygiene":
        result = run_hygiene(ws, CORE, a.db, dry_run=a.dry_run)
    elif a.cmd == "tick":
        result = tick_dispatch(ws, db=a.db, force=a.force, dry_run=a.dry_run,
                               wait_seconds=a.wait_seconds, mode_override=a.mode)
    else:
        sha = a.head or git(CORE, "rev-parse", "HEAD").stdout.strip()
        state = _load_state(ws)
        prev = state.get("last_dreamed_head")
        report = (
            save_dream_report(
                PROJECT,
                a.summary_file.read_text(encoding="utf-8"),
                head=sha,
                prev_head=prev,
                thread_ts=state.get("thread_ts"),
                target_session=state.get("last_target_session"),
            )
            if a.summary_file
            else None
        )
        cursor = state.get("dispatched_session_max_ts")
        if cursor is not None:
            state["last_session_cursor_ts"] = max(cursor, state.get("last_session_cursor_ts", cursor))
        wt_cp = git(CORE, "worktree", "list", "--porcelain")
        active_wts = [
            ln.split(" ", 1)[1].strip()
            for ln in (wt_cp.stdout.splitlines() if wt_cp.returncode == 0 else [])
            if ln.startswith("worktree ") and Path(ln.split(" ", 1)[1].strip()).resolve() != CORE.resolve()
        ]
        pruned_deferred = prune_unfrozen_deferred_verdicts(PROJECT, active_wts)
        state.update(prev_dreamed_head=prev, last_dreamed_head=sha,
                     last_dreamed_at=_now_sh().isoformat(timespec="seconds"))
        _record(ws, state)
        result = {"ok": True, "last_dreamed_head": sha, "saved_report": str(report) if report else None,
                  "last_session_cursor_ts": state.get("last_session_cursor_ts"),
                  "pruned_deferred_verdicts": pruned_deferred}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
