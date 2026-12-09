from __future__ import annotations

from ..files import atomic_write_json
from .deployment import setting

PROJECT_ENTRY = setting("project_entry")

import argparse
from datetime import datetime
import fcntl
import json
import math
from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from typing import Any


from .misc_prescan import scan_misc
from .intentions import prompt_lines as intention_prompt_lines
from .project_evidence import candidate_diff, candidate_index
from .workbench import add_ledger_cli, add_page_args, run_ledger, text_page, tsv_page

from .git_activity import active_worktrees as _active_worktrees, git_head_and_delta as _git_head_and_delta, mtime_snapshot
from .incremental import (  # noqa: E402
    VALID_VERDICT_STATUSES,
    _untracked_bin_changes,
    add_verdict,
    clear_verdict,
    collect_storage_delta,
    determine_dream_mode,
    has_unfrozen_deferred_verdicts,
    load_verdicts,
    prune_unfrozen_deferred_verdicts,
)
from .packaging import (  # noqa: E402
    build_incremental_package,
    build_stage2_refactor_prompt,
    observation_path,
    observation_slice,
    project_summary,
    load_day_agy_usage_by_cid,
    load_stage2_units,
    record_run_metrics,
    reserve_stage2_unit,
    update_stage2_unit,
    write_observation_pack,
)
from .scheduled_runtime import (  # noqa: E402
    CORE_DB,
    DEFAULT_REPORT_QQ_GROUP,
    DREAMING_CHANNEL_ID,
    DREAMING_MODEL,
    LEGACY_DREAM_THREADS,
    PREFERENCE_DREAM_MODEL,
    TZ_SH,
    build_and_publish_daily_qq_report,
    collect_pain_and_entropy,
    collect_session_deltas,
    dispatch_dreaming_turn,
    dreaming_quota_gate,
    format_quota_skip_notice,
    now_sh,
    post_dreaming_display,
    read_slack_channel_visibility,
    record_daily_run,
    resolve_day_lane_target,
    save_dream_report,
    skip_dreaming_for_quota,
)

STATE_DIR = Path(setting("project_state_dir"))
STATE_FILE = STATE_DIR / "state.json"
PREF_DREAM_STATE_FILE = Path(setting("preference_state"))
DOCUMENT_STATE_FILE = Path(setting("document_state"))
AUTHORITY_SOURCE = setting("project_authority")

PROJECTS = setting("projects")
DOCUMENT_PROJECT = setting("document_project")
STORAGE_PROJECT = setting("storage_project")
MISC_PROJECT = setting("unclassified_project")


def _load_state() -> dict[str, Any]:
    if STATE_FILE.is_file():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"projects": {}, "marks": [], "qq_published": {}}


def _save_state(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(STATE_FILE, data)


def _project_active_worktrees(project: str) -> list[str]:
    if project == DOCUMENT_PROJECT:
        return _active_worktrees(Path(setting("document_checkout")))
    spec = PROJECTS.get(project) or {}
    if "repo" in spec:
        return _active_worktrees(Path(spec["repo"]))
    return []


def _running_workspace_turns(workspace: str, *, strict: bool = False) -> list[str]:
    if not CORE_DB.is_file():
        if strict:
            raise FileNotFoundError(CORE_DB)
        return []
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{CORE_DB}?mode=ro", uri=True, timeout=3.0)
        rows = con.execute(
            """
            SELECT t.session_id
            FROM turns t
            JOIN sessions s ON s.session_id = t.session_id
            WHERE json_extract(s.data, '$.workspace') = ?
              AND t.state IN ('running','presenting')
            """,
            (workspace,),
        ).fetchall()
        return [r[0] for r in rows]
    except sqlite3.Error as exc:
        if strict:
            raise ValueError("active Core state unavailable") from exc
        return []
    finally:
        if con is not None:
            con.close()


def inspect_project(
    project: str,
    state: dict[str, Any] | None = None,
    *,
    include_deep_scan: bool = True,
    session_deltas: dict | None = None,
    mode: str = "delta",
    day: str | None = None,
    persist_cache: bool = False,
    storage_delta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if project not in PROJECTS:
        raise SystemExit(f"Unknown project '{project}'. Available: {', '.join(PROJECTS)}")
    spec = PROJECTS[project]
    st = state if state is not None else _load_state()
    proj_state = (st.get("projects") or {}).get(project) or {}
    inspect_root = Path(spec["inspect_root"]) if "inspect_root" in spec else None
    git_repo = ((inspect_root if (inspect_root / ".git").exists() else Path(spec["repo"]))
                if inspect_root else None)
    git_subdir: str | None = None
    if inspect_root and git_repo:
        try:
            rel_sub = inspect_root.resolve().relative_to(git_repo.resolve())
            if str(rel_sub) not in ("", "."):
                git_subdir = str(rel_sub)
        except ValueError:
            git_subdir = None

    last_head = proj_state.get("last_dreamed_head")
    cur_head, new_commits, recent_commits = (
        _git_head_and_delta(git_repo, last_head, subdir=git_subdir) if git_repo else (None, 0, [])
    )
    pending_marks = [
        m for m in (st.get("marks") or [])
        if m.get("project") == project and m.get("status", "pending") == "pending"
    ]
    active_wts = _active_worktrees(Path(spec["repo"])) if git_repo else []
    running_turns = _running_workspace_turns(spec["workspace"]) if git_repo else []
    untracked_bin_changes = (
        sorted(_untracked_bin_changes(inspect_root, proj_state.get("last_dreamed_at")))
        if inspect_root and git_subdir is None and not (inspect_root / ".git").exists()
        else []
    )
    unfrozen_deferred = has_unfrozen_deferred_verdicts(project, active_wts)
    if project == STORAGE_PROJECT and storage_delta is None:
        storage_delta = collect_storage_delta(proj_state)
    deep = (
        collect_pain_and_entropy(
            project,
            inspect_root,
            since_rev=last_head,
            path_prefixes=spec.get("path_prefixes"),
            workspace_hint=spec.get("workspace_hint"),
            skip_twins=True,
        )
        if include_deep_scan and inspect_root
        else {}
    )
    inc_pkg = (
        build_incremental_package(
            project=project,
            day=day or now_sh().date().isoformat(),
            mode=mode,
            inspect_root=inspect_root,
            since_rev=last_head,
            last_dreamed_at=proj_state.get("last_dreamed_at"),
            raw_pain_and_entropy=deep,
            active_worktrees=active_wts,
            running_turns=running_turns,
            session_deltas=session_deltas,
            pending_marks=pending_marks,
            storage_delta=storage_delta,
            persist_cache=persist_cache,
        )
        if include_deep_scan
        else None
    )
    misc_repos, misc_completed = [], {}
    if include_deep_scan and project == MISC_PROJECT:
        misc_repos, repo_candidates, misc_completed = scan_misc(
            project=project, mode=mode, day=day or now_sh().date().isoformat(),
            sessions=(session_deltas or {}).get("sessions") or [], marks=pending_marks,
            previous=proj_state.get("misc_completed", {}),
            running_turns=lambda ws: _running_workspace_turns(ws, strict=True),
            persist=persist_cache,
        )
        seen_marks = {c["key"] for c in repo_candidates if c["kind"].startswith("mark:")}
        combined = [c for c in inc_pkg["candidates"] if c["key"] not in seen_marks] + repo_candidates
        inc_pkg["candidates"] = [{**c, "id": f"C{idx}"} for idx, c in enumerate(combined, 1)]
        inc_pkg["candidate_counts"]["active"] = len(combined)
    intentions = {}
    if doc := spec.get("intentions_doc"):
        path = Path(doc)
        if not path.is_absolute():
            path = (inspect_root or Path(spec["workspace"])) / path
        intentions["intentions_doc"] = str(path)
    return {
        "project": project,
        "generated_at": now_sh().isoformat(timespec="seconds"),
        "misc_repos": misc_repos,
        "misc_completed": misc_completed,
        "title": spec["title"],
        "mode": mode,
        "inspect_root": str(inspect_root) if inspect_root else None,
        "git_repo": str(git_repo) if git_repo else None,
        "archived_dir": spec.get("archived_dir"),
        "delivery_mode": spec.get("delivery_mode"),
        "dreaming_channel": DREAMING_CHANNEL_ID,
        "thread_mode": "per_run",
        "last_dreaming_thread_ts": proj_state.get("thread_ts"),
        "last_target_session": proj_state.get("last_target_session"),
        "model": DREAMING_MODEL,
        "fallback_harnesses": [],
        "current_head": cur_head,
        "last_dreamed_head": last_head,
        "last_dreamed_at": proj_state.get("last_dreamed_at"),
        "new_commits_since_last_dream": new_commits,
        "recent_commits": recent_commits,
        "pending_marks": pending_marks,
        "untracked_bin_changes": untracked_bin_changes,
        "unfrozen_deferred_verdicts": unfrozen_deferred,
        "ls_mtime_observation": mtime_snapshot(inspect_root, TZ_SH) if inspect_root else {},
        "active_worktrees": active_wts,
        "running_workspace_turns": running_turns,
        "session_deltas": session_deltas,
        "storage_delta": storage_delta,
        "incremental": inc_pkg,
        **deep,
        **intentions,
    }


def _build_prompt(day: str, obs: dict[str, Any], *, obs_path: Path, dry_run: bool = False) -> str:
    mode = obs.get("mode") or "delta"
    inc_pkg = obs.get("incremental") or {}
    head = obs.get("current_head")
    span = (f"{obs.get('last_dreamed_head') or 'init'}..{head} (+{obs.get('new_commits_since_last_dream', 0)})"
            if head else "无单一 Git 仓（按会话增量沉淀）")
    return "\n".join([
        f"**{obs['title']} · {day} · {mode}**",
        f"沿用授权 {AUTHORITY_SOURCE}；固定 {DREAMING_MODEL}，fallback=off。",
        f"- HEAD：{span}；检查根：{obs.get('inspect_root') or '-'}。",
        *intention_prompt_lines(obs),
        *project_summary(inc_pkg, obs_path, dry_run=dry_run),
        *(["- 逐仓预扫用 project-dream obs --file 同一观测包 --section misc-repos；未定位/待验项显式登记，不能当作已扫。"
           "仅可按已授权仓自己的交付契约处理，聚合任务不授予写权。"] if obs.get("project") == MISC_PROJECT else []),
        "- 重型改动按跨模块耦合、归档回链、长文重组后的独立验证切线，不按行数；仅既有 Stage 2 路由。",

    ])


def cmd_status(args: argparse.Namespace) -> int:
    state = _load_state()
    names = [args.project] if args.project else list(PROJECTS)
    out = {
        "dreaming_channel": DREAMING_CHANNEL_ID,
        "thread_mode": "per_run",
        "qq_daily_report_group": DEFAULT_REPORT_QQ_GROUP,
        "model": DREAMING_MODEL,
        "fallback_harnesses": [],
        setting("document_schedule_key", "document_schedule_entry"): setting("document_schedule_label"),
        "qq_published_recent": dict(list((state.get("qq_published") or {}).items())[-5:]),
        "projects": [inspect_project(n, state, include_deep_scan=False) for n in names],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    if args.project not in PROJECTS:
        raise SystemExit(f"Unknown project '{args.project}'. Available: {', '.join(PROJECTS)}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / ".state.lock").open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        state = _load_state()
        marks = state.setdefault("marks", [])
        entry = {
            "id": f"dm-{int(time.time() * 1000)}",
            "project": args.project,
            "path": args.path,
            "kind": args.kind,
            "note": args.note,
            "status": "pending",
            "created_at": now_sh().isoformat(timespec="seconds"),
        }
        marks.append(entry)
        _save_state(state)
    print(json.dumps({"ok": True, "mark": entry}, ensure_ascii=False, indent=2))
    return 0


def _find_current_run(pstate: dict[str, Any], day: str | None) -> dict[str, Any] | None:
    runs_by_day = pstate.get("runs_by_day") or {}
    target_rk = pstate.get("last_request_key")
    if not target_rk or not isinstance(runs_by_day, dict):
        return None
    ordered_days: list[str] = []
    for candidate in (day, pstate.get("last_dispatch_day"), now_sh().date().isoformat()):
        if candidate and candidate not in ordered_days:
            ordered_days.append(candidate)
    for d in sorted(runs_by_day, reverse=True):
        if d not in ordered_days:
            ordered_days.append(d)
    for d in ordered_days:
        runs = runs_by_day.get(d) or []
        for run in reversed(runs):
            if isinstance(run, dict) and run.get("request_key") == target_rk:
                return run
    return None


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip()).timestamp()
    except ValueError:
        return None


def _mark_clear_scope(
    current_run: dict[str, Any] | None,
    obs_file: str | Path | None,
) -> tuple[set[str] | None, float | None]:
    """Return (allowed_mark_ids, cutoff_epoch) for --clear-marks, or (None, None) when unscoped."""
    if obs_file:
        obs_path = Path(obs_file)
        if not obs_path.is_file():
            raise FileNotFoundError(obs_path)
    elif current_run and current_run.get("obs_path"):
        obs_path = Path(current_run["obs_path"])
    else:
        obs_path = None

    run_cutoff = _parse_iso_ts(
        (current_run or {}).get("obs_generated_at") or (current_run or {}).get("dispatched_at")
    )
    if obs_path is not None and obs_path.is_file():
        try:
            frozen = json.loads(obs_path.read_text(encoding="utf-8"))
        except Exception:
            if obs_file:
                raise
            frozen = None
        if isinstance(frozen, dict):
            cutoff_ts = _parse_iso_ts(frozen.get("generated_at")) or run_cutoff
            snap_marks = frozen.get("pending_marks")
            if isinstance(snap_marks, list):
                allowed_ids = {
                    str(m["id"])
                    for m in snap_marks
                    if isinstance(m, dict) and m.get("id")
                }
                return allowed_ids, cutoff_ts
            if cutoff_ts is not None:
                return None, cutoff_ts
    if current_run:
        snap_ids = current_run.get("snapshot_mark_ids")
        if isinstance(snap_ids, list):
            return {str(mid) for mid in snap_ids if mid}, run_cutoff
        if run_cutoff is not None:
            return None, run_cutoff
    return None, None


def cmd_mark_complete(args: argparse.Namespace) -> int:
    if args.project not in PROJECTS:
        raise SystemExit(f"Unknown project '{args.project}'. Available: {', '.join(PROJECTS)}")
    spec = PROJECTS[args.project]
    root = Path(spec["inspect_root"]) if "inspect_root" in spec else None
    git_repo = (root if (root / ".git").exists() else Path(spec["repo"])) if root else None
    head = args.head
    if not head and git_repo and (git_repo / ".git").exists():
        head = subprocess.check_output(["git", "-C", str(git_repo), "rev-parse", "HEAD"], text=True).strip()
    summary_body = ""
    if args.summary_file:
        summary_body = Path(args.summary_file).read_text(encoding="utf-8").strip()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    saved_report_path: str | None = None
    with (STATE_DIR / ".state.lock").open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        state = _load_state()
        pstate = state.setdefault("projects", {}).setdefault(args.project, {})
        session_cursor = args.session_cursor_ts
        if session_cursor is None:
            session_cursor = pstate.get("dispatched_session_max_ts")
        if session_cursor is not None:
            old_cursor = pstate.get("last_session_cursor_ts", session_cursor)
            if not math.isfinite(session_cursor) or not old_cursor <= session_cursor <= time.time():
                raise ValueError("Invalid or regressing session cursor")
            pstate["last_session_cursor_ts"] = session_cursor
        prev_head = pstate.get("last_dreamed_head")
        pstate["prev_dreamed_head"] = prev_head
        pstate["last_dreamed_head"] = head
        current_run = _find_current_run(pstate, args.day)
        if args.project == MISC_PROJECT:
            if current_run and current_run.get("obs_path"):
                frozen = json.loads(Path(current_run["obs_path"]).read_text(encoding="utf-8"))
                pstate.setdefault("misc_completed", {}).update(frozen.get("misc_completed") or {})
        pstate["last_dreamed_at"] = now_sh().isoformat(timespec="seconds")
        if args.project == STORAGE_PROJECT:
            avail_map: dict[str, int] = {}
            for mp in ("/", setting("storage_mount")):
                try:
                    vfs = os.statvfs(mp)
                    avail_map[mp] = int(vfs.f_bavail * vfs.f_frsize)
                except OSError:
                    pass
            if avail_map:
                pstate["last_disk_avail_bytes"] = avail_map
        cleared = 0
        preserved_newer_marks = 0
        if args.clear_marks:
            allowed_ids, cutoff_ts = _mark_clear_scope(current_run, getattr(args, "obs_file", None))
            for m in state.get("marks") or []:
                if m.get("project") != args.project or m.get("status") != "pending":
                    continue
                mid = m.get("id")
                should_clear = False
                if allowed_ids is not None:
                    if mid:
                        should_clear = str(mid) in allowed_ids
                    elif cutoff_ts is not None:
                        created_ts = _parse_iso_ts(m.get("created_at"))
                        should_clear = created_ts is not None and created_ts <= cutoff_ts
                elif cutoff_ts is not None:
                    created_ts = _parse_iso_ts(m.get("created_at"))
                    should_clear = created_ts is not None and created_ts <= cutoff_ts
                else:
                    should_clear = True
                if should_clear:
                    m["status"] = "dreamed"
                    m["dreamed_at"] = pstate["last_dreamed_at"]
                    cleared += 1
                else:
                    preserved_newer_marks += 1
        if summary_body:
            saved_report_path = str(
                save_dream_report(
                    args.project,
                    summary_body,
                    day=args.day,
                    head=head,
                    prev_head=prev_head,
                    thread_ts=pstate.get("thread_ts"),
                    target_session=pstate.get("last_target_session"),
                )
            )
        pruned_deferred = prune_unfrozen_deferred_verdicts(args.project, _project_active_worktrees(args.project))
        _save_state(state)
    print(
        json.dumps(
            {
                "ok": True,
                "project": args.project,
                "last_dreamed_head": head,
                "last_session_cursor_ts": pstate.get("last_session_cursor_ts"),
                "cleared_marks": cleared,
                "preserved_newer_marks": preserved_newer_marks,
                "pruned_deferred_verdicts": pruned_deferred,
                "saved_report": saved_report_path,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    if not args.dry_run:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (nullcontext() if args.dry_run else (STATE_DIR / ".state.lock").open("a")) as lf:
        try:
            if lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": False, "skipped": "another project-dream tick is running"}))
            return 0

        state = _load_state()
        names = [args.project] if args.project else list(PROJECTS)
        now = now_sh()
        day = now.date().isoformat()
        mode = determine_dream_mode(now, mode_override=getattr(args, "mode", None))
        start = now.timestamp() - 86400
        cursors = {name: ((state.get("projects") or {}).get(name) or {}).get("last_session_cursor_ts", start)
                   for name in names}
        windows = collect_session_deltas(
            mode="project", since_ts=start, project_cursors=cursors,
            now=now.timestamp(), slack_visibility=read_slack_channel_visibility(), all_sessions_for=MISC_PROJECT,
        )
        results: list[dict[str, Any]] = []
        quota_gate: dict[str, Any] | None = None
        quota_catchup: dict[str, Any] | None = None
        quota_skipped: list[tuple[str, str]] = []

        for name in names:
            window = {"max_ts": windows["max_ts"], "total_count": 0, "sessions": [],
                      **windows["projects"].get(name, {}), "since_ts": cursors[name]}
            proj_state = state.setdefault("projects", {}).setdefault(name, {})
            storage_delta = collect_storage_delta(proj_state) if name == STORAGE_PROJECT else None
            if (
                name == STORAGE_PROJECT
                and not args.dry_run
                and storage_delta
                and storage_delta.get("disks")
                and not proj_state.get("last_disk_avail_bytes")
            ):
                proj_state["last_disk_avail_bytes"] = {
                    mp: int(info["avail_bytes"])
                    for mp, info in storage_delta["disks"].items()
                    if isinstance(info, dict) and info.get("avail_bytes") is not None
                }
            obs_light = inspect_project(
                name, state, include_deep_scan=False, session_deltas=window,
                mode=mode, day=day, storage_delta=storage_delta,
            )
            req_key = (f"project-dream:{name}:{day}" if not args.force
                       else f"project-dream:{name}:{day}:{time.time_ns()}")
            if not args.dry_run and not args.force and proj_state.get("last_request_key") == req_key:
                results.append({"project": name, "dispatched": False, "skipped": "already_dispatched_today"})
                continue
            storage_due = bool(storage_delta and storage_delta.get("needs_llm"))
            base_due = (
                args.force
                or storage_due
                or (obs_light["new_commits_since_last_dream"] > 0)
                or bool(obs_light["pending_marks"])
                or bool(window["total_count"])
                or bool(obs_light.get("untracked_bin_changes"))
                or bool(obs_light.get("unfrozen_deferred_verdicts"))
            )
            precomputed_obs: dict[str, Any] | None = None
            if not base_due and (name == MISC_PROJECT or (mode == "weekly_sweep" and "inspect_root" in PROJECTS[name])):
                precomputed_obs = inspect_project(
                    name, state, include_deep_scan=True, session_deltas=window,
                    mode=mode, day=day, persist_cache=not args.dry_run, storage_delta=storage_delta,
                )
                sweep_active = int(((precomputed_obs.get("incremental") or {}).get("candidate_counts") or {}).get("active", 0))
                due = sweep_active > 0 or any(
                    row["status"] not in ("scanned", "reused") for row in precomputed_obs.get("misc_repos", []))
                if name == MISC_PROJECT and not due and not args.dry_run:
                    proj_state.setdefault("misc_completed", {}).update(precomputed_obs["misc_completed"])
            else:
                due = base_due

            if not due:
                pstate = state.setdefault("projects", {}).setdefault(name, {})
                pstate["last_checked_at"] = now_sh().isoformat(timespec="seconds")
                pstate["last_tick_result"] = "skipped_idle"
                results.append({"project": name, "dispatched": False, "mode": mode,
                                "skipped": "idle_no_new_commits_marks_sessions_or_blockers",
                                "session_delta_count": window["total_count"], "thread_mode": "per_run"})
                continue

            # Upstream quota is a hard limit (fallback=off): skip before deep scan / any turn.
            if quota_gate is None:
                quota_gate = dreaming_quota_gate(DREAMING_MODEL)
            if not quota_gate.get("allowed", True):
                skip = skip_dreaming_for_quota(
                    quota_gate,
                    project_key=name,
                    label=PROJECTS[name]["short_label"],
                    model=DREAMING_MODEL,
                    thread_ts=None,
                    day=day,
                    catchup_service="project-dream.service",
                    dry_run=args.dry_run,
                    catchup=quota_catchup,
                    post_notice=False,
                )
                quota_catchup = skip["catchup"]
                quota_skipped.append((name, PROJECTS[name]["short_label"]))
                if not args.dry_run:
                    pstate = state.setdefault("projects", {}).setdefault(name, {})
                    pstate["last_checked_at"] = now_sh().isoformat(timespec="seconds")
                    pstate["last_tick_result"] = f"skipped_quota:{quota_gate.get('blocked_by')}"
                results.append({**skip, "mode": mode, "session_delta_count": window["total_count"],
                                "max_ts": window["max_ts"], "thread_mode": "per_run"})
                continue

            obs_full = precomputed_obs or inspect_project(
                name, state, include_deep_scan=True, session_deltas=window,
                mode=mode, day=day, persist_cache=not args.dry_run, storage_delta=storage_delta,
            )
            obs_full_bytes = len(json.dumps(obs_full, ensure_ascii=False).encode("utf-8"))
            obs_path = observation_path(day, name, run_key=req_key)
            if not args.dry_run:
                obs_path = write_observation_pack(day, name, obs_full, run_key=req_key)
                obs_full = json.loads(obs_path.read_text(encoding="utf-8"))
            prompt = _build_prompt(day, obs_full, obs_path=obs_path, dry_run=args.dry_run)
            obs_inline_bytes = len(prompt.encode("utf-8"))
            inc_pkg = obs_full.get("incremental") or {}
            cand_counts = inc_pkg.get("candidate_counts") or {}
            thread_title = f"{PROJECTS[name]['title']} ({day})" + (f" {now:%H:%M}" if args.force else "")
            if args.dry_run:
                results.append({
                    "project": name,
                    "mode": mode,
                    "dry_run": True,
                    "dispatched": False,
                    "thread_mode": "per_run",
                    "new_thread_title": thread_title,
                    "model": DREAMING_MODEL,
                    "fallback_harnesses": [],
                    "new_commits": obs_full["new_commits_since_last_dream"],
                    "pending_marks": len(obs_full["pending_marks"]),
                    "session_deltas": window,
                    "candidate_counts": cand_counts,
                    "ast_cache": inc_pkg.get("ast_cache"),
                    "obs_inline_bytes": obs_inline_bytes,
                    "obs_full_bytes": obs_full_bytes,
                    "prompt_preview": prompt[:1500],
                })
                continue

            res = dispatch_dreaming_turn(
                request_key=req_key,
                prompt=prompt,
                thread_ts=None,
                new_thread_title=thread_title,
                channel_id=DREAMING_CHANNEL_ID,
                desired_model=DREAMING_MODEL,
                wait_seconds=args.wait_seconds,
            )
            proj_state["thread_mode"] = "per_run"
            if res.get("thread_ts"):
                proj_state["thread_ts"] = res["thread_ts"]
            if res.get("target_session"):
                proj_state["last_target_session"] = res["target_session"]
            proj_state["runs_by_day"] = record_daily_run(
                proj_state.get("runs_by_day"),
                day,
                {
                    "mode": mode,
                    "thread_ts": res.get("thread_ts"),
                    "target_session": res.get("target_session"),
                    "thread_title": thread_title,
                    "delivery_id": res["delivery_id"],
                    "request_key": req_key,
                    "model": DREAMING_MODEL,
                    "obs_path": str(obs_path) if obs_path else None,
                    "obs_generated_at": obs_full.get("generated_at"),
                    "snapshot_mark_ids": [
                        str(m["id"])
                        for m in (obs_full.get("pending_marks") or [])
                        if isinstance(m, dict) and m.get("id")
                    ],
                    "obs_inline_bytes": obs_inline_bytes,
                    "obs_full_bytes": obs_full_bytes,
                    "delta_candidates_active": cand_counts.get("active", 0),
                    "filtered_by_verdict": cand_counts.get("filtered_by_verdict", 0),
                    "dispatched_at": now_sh().isoformat(timespec="seconds"),
                },
            )
            proj_state.update(
                last_checked_at=now_sh().isoformat(timespec="seconds"),
                last_tick_result="dispatched",
                last_dispatch_day=day,
                last_request_key=req_key,
                last_delivery_id=res["delivery_id"],
                last_delivery_state=res["delivery_state"],
                dispatched_session_max_ts=window["max_ts"],
            )
            _save_state(state)
            results.append({"project": name, "mode": mode, "obs_inline_bytes": obs_inline_bytes,
                            "obs_full_bytes": obs_full_bytes, **res})

        quota_notice: dict[str, Any] | None = None
        if quota_skipped and quota_gate is not None:
            fire_at = (
                datetime.fromisoformat(quota_catchup["fire_at"])
                if quota_catchup and (quota_catchup.get("armed") or quota_catchup.get("dry_run"))
                else None
            )
            combined_label = " / ".join(lbl for _, lbl in quota_skipped)
            rk_scope = quota_skipped[0][0] if args.project else "project-dream"
            notice_text = format_quota_skip_notice(
                quota_gate,
                label=combined_label,
                model=DREAMING_MODEL,
                catchup_at=fire_at,
            )
            notice_rk = f"dreaming-quota-skip:{rk_scope}:{day}"
            notice_delivery: Any = None
            if not args.dry_run:
                try:
                    notice_delivery = post_dreaming_display(
                        thread_ts=None,
                        text=notice_text,
                        request_key=notice_rk,
                    )
                except Exception as exc:
                    notice_delivery = {"error": f"{exc.__class__.__name__}: {exc}"}
            quota_notice = {
                "request_key": notice_rk,
                "projects": [k for k, _ in quota_skipped],
                "notice": notice_text,
                "delivery": notice_delivery,
            }

        if not args.dry_run:
            _save_state(state)
    payload: dict[str, Any] = {"ok": True, "day": day, "thread_mode": "per_run", "results": results}
    if quota_notice is not None:
        payload["quota_notice"] = quota_notice
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_publish_qq(args: argparse.Namespace) -> int:
    day = args.day or now_sh().date().isoformat()
    if not args.dry_run:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (nullcontext() if args.dry_run else (STATE_DIR / ".qq-publish.lock").open("a")) as qlf:
        try:
            if qlf:
                fcntl.flock(qlf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": False, "skipped": "another publish-qq instance is running"}))
            return 0

        state = _load_state()
        pub_map = state.setdefault("qq_published", {})
        prior = pub_map.get(day)
        if prior and prior.get("ok") and not args.force and not args.dry_run:
            print(json.dumps({"ok": True, "skipped": "already_published", "day": day, "prior": prior}, ensure_ascii=False, indent=2))
            return 0

        rev_suffix = ""
        if args.force and prior:
            rev_num = int(prior.get("revision_count", 1)) + 1
            rev_suffix = f"r{rev_num}"

        document_state: dict[str, Any] = {}
        if DOCUMENT_STATE_FILE.is_file():
            try:
                document_state = json.loads(DOCUMENT_STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                document_state = {}
        pref_st: dict[str, Any] = {}
        if PREF_DREAM_STATE_FILE.is_file():
            try:
                pref_st = json.loads(PREF_DREAM_STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                pref_st = {}
        document_thread, document_session = resolve_day_lane_target(
            document_state, day, legacy_thread_ts=LEGACY_DREAM_THREADS[DOCUMENT_PROJECT], db_path=CORE_DB
        )
        lanes: list[dict[str, Any]] = [
            {
                "project": DOCUMENT_PROJECT,
                "label": setting("document_label"),
                "thread_ts": document_thread,
                "session_id": document_session,
                "cursor_advanced_today": str(document_state.get("last_dreamed_at") or "").startswith(day),
                "head_short": str(document_state.get("last_dreamed_head") or "")[:8],
            }
        ]
        for proj_key, spec in PROJECTS.items():
            p_st = (state.get("projects") or {}).get(proj_key) or {}
            th, sid = resolve_day_lane_target(
                p_st, day, legacy_thread_ts=LEGACY_DREAM_THREADS.get(proj_key), db_path=CORE_DB
            )
            lanes.append({
                "project": proj_key,
                "label": spec["short_label"],
                "thread_ts": th,
                "session_id": sid,
                "cursor_advanced_today": str(p_st.get("last_dreamed_at") or "").startswith(day),
                "head_short": str(p_st.get("last_dreamed_head") or "")[:8],
            })
        pref_th, pref_sid = resolve_day_lane_target(
            pref_st, day, legacy_thread_ts=LEGACY_DREAM_THREADS["preference-dream"], db_path=CORE_DB
        )
        lanes.append({
            "project": "preference-dream",
            "label": "Preference Dreaming",
            "thread_ts": pref_th,
            "session_id": pref_sid,
            "saved_report_only": True,
        })

        def _load_stage2() -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for lane in lanes:
                pk = lane["project"]
                units = list((load_stage2_units(day, pk).get("units") or {}).values())
                if units:
                    out[pk] = units
            return out

        res = build_and_publish_daily_qq_report(
            day=day,
            lanes=lanes,
            stage2_loader=_load_stage2,
            qq_group=args.qq_group,
            wait_pending_seconds=args.wait_pending_seconds,
            revision_suffix=rev_suffix,
            dry_run=args.dry_run,
        )
        if not args.dry_run and res.get("ok"):
            _record_day_metrics(day, state=state, document_state=document_state, pref_st=pref_st, stage2_by_project=_load_stage2())
            with (STATE_DIR / ".state.lock").open("w") as slf:
                fcntl.flock(slf.fileno(), fcntl.LOCK_EX)
                fresh_state = _load_state()
                fresh_pub = fresh_state.setdefault("qq_published", {})
                prev_cnt = int((fresh_pub.get(day) or {}).get("revision_count", 0))
                fresh_pub[day] = {
                    "ok": True,
                    "published_at": now_sh().isoformat(timespec="seconds"),
                    "qq_group": args.qq_group,
                    "revision_count": prev_cnt + 1,
                    "mode": res.get("mode"),
                    "active_projects": res.get("active_projects", []),
                    "page_count": res.get("page_count", 0),
                    "receipt": res.get("receipt"),
                }
                _save_state(fresh_state)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1


ALL_VERDICT_PROJECTS = (*PROJECTS, DOCUMENT_PROJECT, "preference-dream")
STAGE2_SPECS = setting("stage2_projects")


def _record_day_metrics(
    day: str,
    *,
    state: dict[str, Any],
    document_state: dict[str, Any],
    pref_st: dict[str, Any],
    stage2_by_project: dict[str, list[dict[str, Any]]],
    include_agy_usage: bool = True,
) -> list[dict[str, Any]]:
    agy_usage = load_day_agy_usage_by_cid(day) if include_agy_usage else {}
    rows: list[dict[str, Any]] = []
    sources: list[tuple[str, dict[str, Any]]] = [
        (DOCUMENT_PROJECT, document_state),
        *[(pk, (state.get("projects") or {}).get(pk) or {}) for pk in PROJECTS],
        ("preference-dream", pref_st),
    ]
    for pk, st_entry in sources:
        day_runs = (st_entry.get("runs_by_day") or {}).get(day) or []
        s2_units = stage2_by_project.get(pk) or []
        for run in day_runs:
            sid = run.get("target_session")
            if not sid and run.get("thread_ts"):
                _, sid = resolve_day_lane_target(st_entry, day, db_path=CORE_DB)
            rows.append(record_run_metrics(
                day=day,
                project=pk,
                stage="stage1",
                session_id=sid,
                mode=run.get("mode") or "delta",
                obs_inline_bytes=run.get("obs_inline_bytes"),
                obs_full_bytes=run.get("obs_full_bytes"),
                delta_candidates_active=run.get("delta_candidates_active"),
                filtered_by_verdict=run.get("filtered_by_verdict"),
                stage2_units_dispatched=len(s2_units),
                effective_change=str(st_entry.get("last_dreamed_at") or st_entry.get("last_completed_at") or "").startswith(day),
                agy_usage_by_cid=agy_usage,
                obs_path=run.get("obs_path"),
            ))
        for u in s2_units:
            if not isinstance(u, dict):
                continue
            rows.append(record_run_metrics(
                day=day,
                project=pk,
                stage=f"stage2:{u.get('unit_id')}",
                session_id=u.get("target_session"),
                mode="stage2",
                effective_change=(u.get("status") == "done"),
                agy_usage_by_cid=agy_usage,
            ))
    return rows


def _resolve_commit_sha(repo: Path, ref: str) -> str | None:
    cp = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True, text=True, check=False,
    )
    return cp.stdout.strip() if cp.returncode == 0 and cp.stdout.strip() else None


def _advance_direct_commit_cursor(repo: Path, day: str, project: str) -> bool:
    """Advance last_dreamed_head to HEAD iff every commit in last_dreamed_head..HEAD is a done Stage 2 unit."""
    units_data = load_stage2_units(day, project).get("units") or {}
    done_shas: set[str] = set()
    for u in units_data.values():
        if isinstance(u, dict) and u.get("status") == "done" and u.get("commit_sha"):
            full = _resolve_commit_sha(repo, str(u["commit_sha"]))
            if full:
                done_shas.add(full)
    if not done_shas:
        return False
    cur_head = _resolve_commit_sha(repo, "HEAD")
    if not cur_head:
        return False

    def _try_update(pstate: dict[str, Any]) -> bool:
        last_head = pstate.get("last_dreamed_head")
        if not last_head:
            return False
        resolved_last = _resolve_commit_sha(repo, str(last_head))
        if not resolved_last or resolved_last == cur_head:
            return False
        rev_cp = subprocess.run(
            ["git", "-C", str(repo), "rev-list", f"{resolved_last}..{cur_head}"],
            capture_output=True, text=True, check=False,
        )
        if rev_cp.returncode != 0:
            return False
        between = [ln.strip() for ln in rev_cp.stdout.splitlines() if ln.strip()]
        if between and set(between).issubset(done_shas):
            pstate["prev_dreamed_head"] = last_head
            pstate["last_dreamed_head"] = cur_head
            pstate["last_dreamed_at"] = now_sh().isoformat(timespec="seconds")
            return True
        return False

    if project == DOCUMENT_PROJECT:
        if not DOCUMENT_STATE_FILE.is_file():
            return False
        with DOCUMENT_STATE_FILE.with_suffix(".lock").open("a") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                sp_st = json.loads(DOCUMENT_STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                return False
            if not isinstance(sp_st, dict) or not _try_update(sp_st):
                return False
            atomic_write_json(DOCUMENT_STATE_FILE, sp_st)
            return True

    if project in PROJECTS:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / ".state.lock").open("w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            st = _load_state()
            pstate = st.setdefault("projects", {}).setdefault(project, {})
            if not _try_update(pstate):
                return False
            _save_state(st)
            return True
    return False


def cmd_verdict(args: argparse.Namespace) -> int:
    if args.verdict_cmd == "list":
        print(json.dumps(load_verdicts(args.project), ensure_ascii=False, indent=2))
        return 0
    if args.verdict_cmd == "clear":
        print(json.dumps(clear_verdict(args.project, args.key), ensure_ascii=False, indent=2))
        return 0
    wts = [w.strip() for w in (args.worktrees or "").split(",") if w.strip()]
    if args.status == "deferred_active" and not wts:
        wts = _project_active_worktrees(args.project)
    try:
        out = add_verdict(
            args.project,
            key=args.key,
            status=args.status,
            fingerprint=args.fingerprint,
            reason=args.reason,
            worktrees=wts or None,
            baseline_reads=args.baseline_reads,
            day=args.day,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_dispatch_refactor(args: argparse.Namespace) -> int:
    spec = STAGE2_SPECS[args.project]
    day = args.day or now_sh().date().isoformat()
    raw_files: list[str] = []
    for item in args.files:
        raw_files.extend(p.strip() for p in item.split(",") if p.strip())
    model = spec["model"]
    req_key = f"project-dream-s2:{args.project}:{day}:{args.unit_id}"
    thread_title = f"Dreaming Refactor · {spec['short_label']} · {args.unit_id} ({day})"
    frozen = load_stage2_units(day, args.project)["units"].get(args.unit_id) or {}
    if not args.dry_run and frozen.get("status") in ("dispatched", "done"):
        print(json.dumps({"ok": True, "reused": True, **frozen}, ensure_ascii=False, indent=2))
        return 0
    if not args.dry_run and frozen.get("status") == "reserved" and frozen.get("request"):
        return _dispatch_stage2_reserved(day, args.project, args.unit_id, frozen["request"], args.wait_seconds)

    spec_path = Path(args.spec_file)
    if not spec_path.is_file():
        raise SystemExit(f"Spec file not found: {spec_path}")
    spec_text = spec_path.read_text(encoding="utf-8")
    if _stage2_quota_blocked(model):
        return 0

    from .packaging import _norm_rel_files
    norm_files = _norm_rel_files(raw_files, Path(spec["repo"]))
    if not norm_files:
        print(json.dumps({"ok": False, "error": "empty_files"}, ensure_ascii=False, indent=2))
        return 1
    prompt = build_stage2_refactor_prompt(
        day=day, project=args.project, short_label=spec["short_label"],
        unit_id=args.unit_id, title=args.title, files=norm_files, spec_text=spec_text,
        verify_cmd=args.verify_cmd, delivery_hint=spec["delivery_hint"], model=model,
        authority_source=AUTHORITY_SOURCE,
    )
    request = dict(request_key=req_key, prompt=prompt, thread_ts=None, new_thread_title=thread_title,
                   channel_id=DREAMING_CHANNEL_ID, desired_model=model)
    if args.dry_run:
        existing_units = load_stage2_units(day, args.project).get("units") or {}
        conflicts = [
            {"unit_id": oid, "status": o.get("status"), "overlap_files": sorted(set(norm_files) & set(o.get("files") or []))}
            for oid, o in existing_units.items()
            if oid != args.unit_id and o.get("status") != "aborted" and (set(norm_files) & set(o.get("files") or []))
        ]
        if conflicts:
            print(json.dumps({"ok": False, "error": "file_overlap", "conflicts": conflicts}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({
            "ok": True, "dry_run": True, "dispatched": False, "request_key": req_key,
            "new_thread_title": thread_title, "model": model, "fallback_harnesses": [],
            "files": norm_files, "prompt_bytes": len(prompt.encode("utf-8")), "prompt_preview": prompt[:1000],
        }, ensure_ascii=False, indent=2))
        return 0

    ok_res, res_info = reserve_stage2_unit(
        day=day, project=args.project, unit_id=args.unit_id, title=args.title, files=norm_files,
        verify_cmd=args.verify_cmd, spec_file=str(spec_path.resolve()), model=model,
        repo_root=Path(spec["repo"]), request=request,
    )
    if not ok_res:
        print(json.dumps(res_info, ensure_ascii=False, indent=2))
        return 1
    if res_info.get("existing"):
        print(json.dumps({"ok": True, "reused": True, **res_info["unit"]}, ensure_ascii=False, indent=2))
        return 0

    return _dispatch_stage2_reserved(day, args.project, args.unit_id, res_info["unit"]["request"], args.wait_seconds)


def _stage2_quota_blocked(model):
    gate = dreaming_quota_gate(model)
    if gate.get("allowed", True):
        return False
    print(json.dumps({"ok": False, "dispatched": False, "skipped": gate.get("blocked_by") or "quota_exhausted"},
                     ensure_ascii=False, indent=2))
    return True


def _dispatch_stage2_reserved(day, project, unit_id, request, wait_seconds):
    if _stage2_quota_blocked(request["desired_model"]):
        return 0
    dispatched = dispatch_dreaming_turn(**request, wait_seconds=wait_seconds)
    updated = update_stage2_unit(day, project, unit_id, {
        "status": "dispatched" if dispatched["ok"] else "reserved",
        "request_key": request["request_key"],
        "thread_title": request["new_thread_title"],
        "delivery_id": dispatched["delivery_id"],
        "delivery_state": dispatched["delivery_state"],
        "thread_ts": dispatched.get("thread_ts"),
        "target_session": dispatched.get("target_session"),
        "dispatched_at": now_sh().isoformat(timespec="seconds"),
    })
    print(json.dumps({"ok": dispatched["ok"], **updated}, ensure_ascii=False, indent=2))
    return 0 if dispatched["ok"] else 1


def cmd_mark_refactor_complete(args: argparse.Namespace) -> int:
    day = args.day or now_sh().date().isoformat()
    summary = Path(args.summary_file).read_text(encoding="utf-8").strip() if args.summary_file else ""
    updated = update_stage2_unit(day, args.project, args.unit_id, {
        "status": args.status,
        "summary": summary,
        "commit_sha": args.commit_sha,
        "completed_at": now_sh().isoformat(timespec="seconds"),
    })
    head_advanced = False
    spec = STAGE2_SPECS[args.project]
    if args.status == "done" and args.commit_sha and spec.get("direct_commit"):
        head_advanced = _advance_direct_commit_cursor(Path(spec["repo"]), day, args.project)
    print(json.dumps({"ok": True, "head_advanced": head_advanced, "unit": updated}, ensure_ascii=False, indent=2))
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    day = args.day or now_sh().date().isoformat()
    state = _load_state()
    document_state = json.loads(DOCUMENT_STATE_FILE.read_text(encoding="utf-8")) if DOCUMENT_STATE_FILE.is_file() else {}
    pref_st = json.loads(PREF_DREAM_STATE_FILE.read_text(encoding="utf-8")) if PREF_DREAM_STATE_FILE.is_file() else {}
    stage2_by_project = {
        pk: list((load_stage2_units(day, pk).get("units") or {}).values())
        for pk in (DOCUMENT_PROJECT, *PROJECTS)
    }
    rows = _record_day_metrics(
        day, state=state, document_state=document_state, pref_st=pref_st,
        stage2_by_project=stage2_by_project, include_agy_usage=not args.skip_usage,
    )
    print(json.dumps({"ok": True, "day": day, "recorded": len(rows), "rows": rows}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="project-dream",
        description="跨项目增量 Project Dreaming 自回收调度、裁决账本、Stage 2 隔离重构派单与 QQ 目标群可读日报投递。",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="查看各项目 Dreaming 游标、#dreaming 线程绑定与近期 QQ 日报投递状态")
    p_st.add_argument("--project", choices=tuple(PROJECTS), default=None)

    p_in = sub.add_parser("inspect", help="输出指定项目的完整 0-LLM 实况观测包（24h 痛点 Trace + 变更邻域 + 增量分叉候选）")
    p_in.add_argument("--project", choices=tuple(PROJECTS), required=True)
    p_in.add_argument("--mode", choices=("auto", "delta", "weekly_sweep"), default="auto")

    p_mk = sub.add_parser("mark", help="工作线程在途记录跨模块噪音/孪生函数/过时文档/残留旧约束线索至 Dreaming 缓冲池")
    p_mk.add_argument("--project", choices=tuple(PROJECTS), required=True)
    p_mk.add_argument("--path", required=True, help="目标相对或绝对路径")
    p_mk.add_argument("--kind", choices=("stale-doc", "twin-func", "dead-code", "clutter", "stale-constraint"), required=True)
    p_mk.add_argument("--note", required=True, help="1句话观察依据")

    p_tk = sub.add_parser("tick", help="定时预检并在 #dreaming 按次开新线程派发增量 Dreaming 任务（无演进 0-Token 跳过）")
    p_tk.add_argument("--project", choices=tuple(PROJECTS), default=None)
    p_tk.add_argument("--mode", choices=("auto", "delta", "weekly_sweep"), default="auto",
                      help="auto=周一至周六 delta、周日 weekly_sweep")
    p_tk.add_argument("--force", action="store_true", help="即使无新提交或缓冲线索也强制派发")
    p_tk.add_argument("--dry-run", action="store_true", help="仅预览观测快照与派单载荷，不写 Outbox")
    p_tk.add_argument("--wait-seconds", type=float, default=10.0)
    p_obs = sub.add_parser("obs", help="读取已落盘观测包的指定切片")
    p_obs.add_argument("--file", type=Path, required=True)
    p_obs.add_argument("--section", choices=("candidates", "sessions", "map", "misc-repos", "cross-thread", "all"), default="all")
    p_obs.add_argument("--format", choices=("json", "tsv"))
    p_obs.add_argument("--id", help="Point read a repo ID, cross-thread key or session ID")
    add_page_args(p_obs)
    diff = sub.add_parser("candidate-diff", help="Read a candidate and its revision-anchored patch")
    diff.add_argument("--file", type=Path, required=True)
    diff.add_argument("--id", required=True)
    add_page_args(diff)
    add_ledger_cli(sub)
    p_delta = sub.add_parser("sessions", help="按已派发的时间窗分页查询项目增量会话")
    p_delta.add_argument("--project", choices=(*PROJECTS, DOCUMENT_PROJECT), required=True)
    p_delta.add_argument("--since-ts", type=float, required=True)
    p_delta.add_argument("--until-ts", type=float, required=True)
    p_delta.add_argument("--offset", type=int, default=0)

    p_mc = sub.add_parser("mark-complete", help="Dreaming 验证完成后推进项目 Git HEAD 游标、持久化三段式结论并结清缓冲线索")
    p_mc.add_argument("--project", choices=tuple(PROJECTS), required=True)
    p_mc.add_argument("--head", default=None)
    p_mc.add_argument("--session-cursor-ts", type=float, default=None)
    p_mc.add_argument("--summary-file", default=None, help="三段式 Markdown 结论文件路径（随游标推进原子持久化，防汇报流断连丢失）")
    p_mc.add_argument("--day", default=None, help="结论归属日期 YYYY-MM-DD（默认今日 Asia/Shanghai）")
    p_mc.add_argument("--obs-file", default=None, help="本轮观测包 obs.json 路径（用于 --clear-marks 精确截断；默认按当前派单记录解析）")
    p_mc.add_argument("--clear-marks", action="store_true")

    p_vd = sub.add_parser("verdict", help="维护内容哈希自失效裁决账本（verdicts.json），消除跨天重复误报")
    vd_sub = p_vd.add_subparsers(dest="verdict_cmd", required=True)
    p_va = vd_sub.add_parser("add", help="登记一条自失效裁决")
    p_va.add_argument("--project", choices=ALL_VERDICT_PROJECTS, required=True)
    p_va.add_argument("--key", required=True)
    p_va.add_argument("--status", choices=VALID_VERDICT_STATUSES, required=True)
    p_va.add_argument("--fingerprint", required=True)
    p_va.add_argument("--reason", required=True)
    p_va.add_argument("--worktrees", default=None, help="deferred_active 绑定的活跃 worktree 路径（逗号分隔）")
    p_va.add_argument("--baseline-reads", type=int, default=None, help="痛点文件基线读次数（2x 恶化时自动重入）")
    p_va.add_argument("--day", default=None)
    p_vl = vd_sub.add_parser("list", help="查看项目已登记裁决")
    p_vl.add_argument("--project", choices=ALL_VERDICT_PROJECTS, required=True)
    p_vc = vd_sub.add_parser("clear", help="清除指定裁决键")
    p_vc.add_argument("--project", choices=ALL_VERDICT_PROJECTS, required=True)
    p_vc.add_argument("--key", required=True)

    p_dr = sub.add_parser("dispatch-refactor", help="按改动耦合把重型改码、归档或长文重组交既有项目 Stage 2（含文件互斥及配额门禁）")
    p_dr.add_argument("--project", choices=tuple(STAGE2_SPECS), required=True)
    p_dr.add_argument("--unit-id", required=True, help="简短唯一重构单元标识（如 merge-retry-helper）")
    p_dr.add_argument("--title", required=True, help="重构简短标题")
    p_dr.add_argument("--files", action="append", required=True, help="目标文件（逗号分隔或多次传入，与同晚其他单元互斥）")
    p_dr.add_argument("--spec-file", required=True, help="重构规格 Markdown 绝对路径（<= 8 KiB）")
    p_dr.add_argument("--verify-cmd", required=True, help="聚焦验证命令")
    p_dr.add_argument("--day", default=None)
    p_dr.add_argument("--wait-seconds", type=float, default=10.0)
    p_dr.add_argument("--dry-run", action="store_true")

    p_mrc = sub.add_parser("mark-refactor-complete", help="Stage 2 隔离重构完成后登记结果并按需安全推进直提交仓游标")
    p_mrc.add_argument("--project", choices=tuple(STAGE2_SPECS), required=True)
    p_mrc.add_argument("--unit-id", required=True)
    p_mrc.add_argument("--status", choices=("done", "aborted"), required=True)
    p_mrc.add_argument("--summary-file", default=None)
    p_mrc.add_argument("--commit-sha", default=None)
    p_mrc.add_argument("--day", default=None)

    p_met = sub.add_parser("metrics", help="汇总并写入当日增量效率账本（metrics.jsonl）")
    p_met.add_argument("--day", default=None)
    p_met.add_argument("--skip-usage", action="store_true")

    p_qq = sub.add_parser("publish-qq", help="汇总当日全项目 #dreaming（含 Stage 2）产出并渲染可读图片日报同步投递至 QQ 目标群")
    p_qq.add_argument("--day", default=None, help="目标日期 YYYY-MM-DD（默认今日 Asia/Shanghai）")
    p_qq.add_argument("--qq-group", default=DEFAULT_REPORT_QQ_GROUP, help=f"目标 QQ 群号（默认 {DEFAULT_REPORT_QQ_GROUP}）")
    p_qq.add_argument("--wait-pending-seconds", type=float, default=1200.0, help="若有在跑 #dreaming 轮次时的最大等待秒数（默认 1200s）")
    p_qq.add_argument("--force", action="store_true", help="即使当日已发布过也生成新修订号补发")
    p_qq.add_argument("--dry-run", action="store_true", help="仅生成汇总 Markdown 预览而不渲染或发信")

    args = ap.parse_args(argv)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "inspect":
        eff_mode = determine_dream_mode(now_sh(), mode_override=args.mode)
        print(json.dumps(inspect_project(args.project, include_deep_scan=True, mode=eff_mode), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "mark":
        return cmd_mark(args)
    if args.cmd == "tick":
        return cmd_tick(args)
    if args.cmd == "obs":
        selected = observation_slice(json.loads(args.file.read_text(encoding="utf-8")), args.section)
        if args.id and args.section in ("misc-repos", "sessions", "cross-thread"):
            if args.section == "cross-thread":
                selected = (selected or {})[args.id]
            else:
                items = selected if args.section == "misc-repos" else selected.get("sessions", [])
                key = "id" if args.section == "misc-repos" else "session_id"
                selected = next(row for row in items if row[key] == args.id)
            print(text_page(json.dumps(selected, ensure_ascii=False, indent=2), args.offset, args.budget))
            return 0
        if args.section == "candidates" and args.format != "json":
            print(candidate_index(selected, offset=args.offset, budget=args.budget))
        elif args.section == "misc-repos" and args.format != "json":
            print(tsv_page([(r["id"], r["status"], r.get("repo"), r.get("workspace"), r.get("candidates"))
                            for r in selected], ("id", "status", "repo", "workspace", "candidates"),
                           offset=args.offset, budget=args.budget, point_read="obs --section misc-repos --id ID"))
        elif args.section == "sessions" and args.format != "json":
            rows = [(s["session_id"], s.get("channel"), s.get("workspace"), s.get("completed_turns"))
                    for s in (selected or {}).get("sessions", [])]
            if (selected or {}).get("total_count", 0) > len(rows):
                print(f"# frozen_initial_rows={len(rows)} full_total={selected['total_count']}; use sessions CLI for later rows")
            print(tsv_page(rows, ("session_id", "channel", "workspace", "turns"), offset=args.offset,
                           budget=args.budget, point_read="obs --section sessions --id ID"))
        elif args.section == "cross-thread" and args.format != "json":
            if selected is None:
                print("# cross-thread evidence unavailable")
            else:
                print(tsv_page([(k, len(v) if isinstance(v, (list, dict)) else v) for k, v in selected.items()],
                               ("key", "count_or_value"), offset=args.offset, budget=args.budget,
                               point_read="obs --section cross-thread --id KEY"))
        elif args.section == "map" and args.format != "json":
            print(text_page(selected, args.offset, args.budget))
        else:
            print(selected if isinstance(selected, str) else json.dumps(selected, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "candidate-diff":
        obs = json.loads(args.file.read_text(encoding="utf-8"))
        print(text_page(candidate_diff(obs, args.id), args.offset, args.budget))
        return 0
    if args.cmd == "workbench":
        run_ledger(args)
        return 0
    if args.cmd == "sessions":
        print(json.dumps(collect_session_deltas(
            mode="project", project=args.project, since_ts=args.since_ts, now=args.until_ts,
            offset=args.offset, slack_visibility=read_slack_channel_visibility(),
        ), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "mark-complete":
        return cmd_mark_complete(args)
    if args.cmd == "verdict":
        return cmd_verdict(args)
    if args.cmd == "dispatch-refactor":
        return cmd_dispatch_refactor(args)
    if args.cmd == "mark-refactor-complete":
        return cmd_mark_refactor_complete(args)
    if args.cmd == "metrics":
        return cmd_metrics(args)
    if args.cmd == "publish-qq":
        return cmd_publish_qq(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
