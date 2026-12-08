from __future__ import annotations

from ..files import atomic_write_json
from .deployment import load_repo_audit, render_prompt, setting

REPORT_REVERT_CHECKOUT = setting("report_revert_checkout")

PROJECT_ENTRY = setting("project_entry")

from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

from .session_deltas import collect_session_deltas, read_slack_channel_visibility

TZ_SH = ZoneInfo(setting("timezone"))
CORTEX_CONFIG = Path(os.environ.get("CORTEX_CONFIG", setting("cortex_config")))
CORE_DB = Path(setting("core_db"))
REPO_MAINT_AUDIT = Path(setting("repo_maint_audit"))
DREAMING_WORKSPACE = Path(setting("workspace"))
QQ_IMAGE_DELIVERY_ROOT = DREAMING_WORKSPACE / ".qq-image-delivery"
DREAM_REPORTS_DIR = Path(setting("reports_dir"))
CORTEX_MD_RENDER = Path(setting("markdown_renderer"))  # legacy fallback; PATH lookup wins


def _markdown_renderer():
    for name in ("md-render", "azimuth-md-render", "cortex-md-render"):
        if path := shutil.which(name):
            return path
    return str(CORTEX_MD_RENDER) if CORTEX_MD_RENDER.is_file() else None

DREAMING_CHANNEL_ID = setting("channel_id")
DREAMING_TEAM_ID = setting("team_id")
DREAMING_MODEL = setting("project_model")
PREFERENCE_DREAM_MODEL = setting("preference_model")
LEGACY_DREAM_THREADS = setting("legacy_threads")
PER_RUN_CUTOVER_DAY = setting("per_run_cutover_day")
DEFAULT_REPORT_QQ_GROUP = setting("report_qq_group")  # default report target QQ group

def now_sh() -> datetime:
    return datetime.now(TZ_SH)


def _load_audit_module() -> Any:
    return load_repo_audit(REPO_MAINT_AUDIT)


def collect_pain_and_entropy(
    name: str,
    inspect_root: Path,
    *,
    since_rev: str | None = None,
    path_prefixes: list[str] | None = None,
    workspace_hint: str | None = None,
    pain_window: str = "24h",
    skip_twins: bool = False,
) -> dict[str, Any]:
    """Collect 24h daytime worker friction + diff-neighborhood & entropy scan."""
    mod = _load_audit_module()
    prefixes = list(dict.fromkeys([str(inspect_root), *(path_prefixes or [])]))

    traces = mod.analyze_traces(
        since_spec=pain_window,
        workspace_filter=workspace_hint,
        path_prefixes=prefixes,
        exclude_dreaming=True,
    )
    ext_blob = mod._load_external_runtime_text()
    ent = mod.analyze_repo_entropy(
        name,
        str(inspect_root),
        min_jaccard=0.70,
        ext_runtime_blob=ext_blob,
        since_rev=since_rev,
        skip_twins=skip_twins,
    )

    pain_24h = {
        "window": pain_window,
        "daytime_workspace_reads": traces.get("total_workspace_file_reads", 0),
        "same_session_repeat_reads": traces.get("same_session_repeat_reads", 0),
        "agy_sliced_read_ratio": traces.get("agy_sliced_read_ratio", 0.0),
        "top_reread_or_sliced_docs": (traces.get("top_doc_config_read_hotspots") or [])[:8],
        "wasted_or_bloated_doc_reads": (traces.get("wasted_or_bloated_doc_reads") or [])[:8],
        "top_sliced_code_hotspots": (traces.get("top_multi_chunk_code_files") or [])[:8],
        "wakeup_retry_clusters": (traces.get("wakeup_retry_clusters") or [])[:6],
    }

    entropy_digest = {
        "docs_snr": ent.get("docs_snr"),
        "diff_neighborhood": ent.get("diff_neighborhood"),
        "twin_counts": {
            "total_ge_070": ent.get("twin_function_pair_count", 0),
            "diverged_070_to_092": ent.get("diverged_twin_pair_count", 0),
            "exact_gt_092": ent.get("exact_clone_pair_count", 0),
            "in_diff_neighborhood": len(ent.get("diff_neighborhood_twins") or []),
        },
        "diff_neighborhood_twins": (ent.get("diff_neighborhood_twins") or [])[:10],
        "diverged_twin_pairs_070_092": (ent.get("diverged_twin_pairs") or [])[:10],
        "exact_clone_pairs_gt_092": (ent.get("exact_clone_pairs") or [])[:6],
        "unreferenced_or_zombie_modules": (ent.get("unreferenced_or_zombie_modules") or [])[:10],
        "residual_staging_clones": ent.get("residual_staging_clones") or [],
    }
    return {
        "daytime_worker_friction_24h": pain_24h,
        "entropy_and_diff_scan": entropy_digest,
    }


def _session_matches_pin(sess: Any, model: str) -> bool:
    from cortex.model_selection import baseline
    choice = baseline(sess)
    return (
        sess.harness == "agy"
        and sess.config.get("model") == model
        and sess.config.get("fallback_harnesses") == []
        and not sess.config.get("carbon_fallback_auto_disabled")
        and choice.get("model") == model
        and choice.get("backend") == "agy"
    )


def _pin_model(store: Any, sess: Any, model: str) -> Any:
    """Persist an exact AGY choice and disable fallback without changing input mode."""
    from cortex.model_selection import apply_choice

    choice = {"backend": "agy", "model": model, "executable": setting("harness_executable")}
    if _session_matches_pin(sess, model):
        return sess
    updated = apply_choice(sess, choice, bind=True)
    cfg = {**updated.config, "fallback_harnesses": []}
    cfg.pop("carbon_fallback_auto_disabled", None)
    updated = replace(updated, config=cfg)
    mode_row = store.db.execute("SELECT default_mode FROM sessions WHERE session_id=?", (sess.session_id,)).fetchone()
    with store.tx():
        store.put_session(updated, default_mode=mode_row[0] if mode_row else "steer")
    return updated


def _open_dreaming_bindings() -> tuple[Any, Any]:
    cfg = json.loads(CORTEX_CONFIG.read_text(encoding="utf-8"))

    from cortex.configuration import open_store
    from cortex.routes import RouteTable
    from importlib import import_module
    SlackBindings = import_module(setting("slack_bindings_module")).SlackBindings

    routes_path = Path(cfg.get("routes_file") or Path(cfg["state_dir"]) / "routes.json")
    slack = cfg["providers"]["slack"]
    store = open_store(cfg)
    try:
        return store, SlackBindings(
            store, slack.get("config_file") or slack["legacy_config"], routes=RouteTable(routes_path,root=cfg), root=cfg
        )
    except BaseException:
        store.close()
        raise


def bind_dreaming_thread(thread_ts: str, model: str) -> str:
    """Register an already delivered Slack display root, without dispatching a turn."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+", thread_ts):
        raise ValueError("Expected a Slack root timestamp")
    store, bindings = _open_dreaming_bindings()
    try:
        from cortex.contracts import Target

        main = bindings.resolve(Target("slack", DREAMING_CHANNEL_ID, None), _persist=True)
        _pin_model(store, main, DREAMING_MODEL)
        target = bindings.resolve(Target("slack", DREAMING_CHANNEL_ID, thread_ts), _persist=True)
        if target.session_id == main.session_id:
            raise ValueError("Dreaming root resolved to the channel main session")
        return _pin_model(store, target, model).session_id
    finally:
        store.close()


def dispatch_dreaming_turn(
    *,
    request_key: str,
    prompt: str,
    new_thread_title: str,
    thread_ts: str | None = None,
    channel_id: str = DREAMING_CHANNEL_ID,
    desired_model: str = DREAMING_MODEL,
    wait_seconds: float = 10.0,
) -> dict[str, Any]:
    """Dispatch with a Carbon channel main, a fresh per-run thread by default, and no fallback."""
    store, bindings = _open_dreaming_bindings()
    route = {
        "backend": "agy",
        "model": desired_model,
        "executable": setting("harness_executable"),
    }

    try:
        from cortex.contracts import Part, Target
        from cortex.egress.service import Egress

        source_sess = bindings.resolve(Target("slack", channel_id, None), _persist=True)

        def pin_thread(ts: str) -> Any:
            target_session = bindings.resolve(Target("slack", channel_id, ts), _persist=True)
            if target_session.session_id == source_sess.session_id:
                raise ValueError("Dreaming root resolved to the channel main session")
            return _pin_model(store, target_session, desired_model)

        source_sess = _pin_model(store, source_sess, DREAMING_MODEL)
        existing = store.db.execute(
            "SELECT delivery_id FROM deliveries WHERE source_session=? AND request_key=?",
            (source_sess.session_id, request_key),
        ).fetchone()

        target_session_id: str | None = None
        if existing:
            delivery_id = existing["delivery_id"]
            if thread_ts:
                target_session_id = f"slack:{DREAMING_TEAM_ID}:{channel_id}:{thread_ts}"
        else:
            parts = (Part("text", text=prompt),)
            if thread_ts:
                target_sess = pin_thread(thread_ts)
                target_session_id = target_sess.session_id
                has_pending = (
                    store.db.execute(
                        "SELECT 1 FROM inbox WHERE session_id=? AND state IN ('preparing','queued','staged','processing') LIMIT 1",
                        (target_sess.session_id,),
                    ).fetchone()
                    is not None
                )
                if not store.active_turn(target_sess.session_id) and not has_pending:
                    clean_cfg = {
                        **target_sess.config,
                        "native_sessions": {},
                        "scheduled_isolated": True,
                        "context_epoch_at": time.time(),
                    }
                    clean_cfg.pop("context_snapshot", None)
                    clean_cfg.pop("context_rebuild_request", None)
                    mode_row = store.db.execute(
                        "SELECT default_mode FROM sessions WHERE session_id=?",
                        (target_sess.session_id,),
                    ).fetchone()
                    target_sess = replace(target_sess, native_session_id=None, config=clean_cfg)
                    with store.tx():
                        store.put_session(target_sess, default_mode=mode_row[0] if mode_row else "steer")
                target = Target("slack", channel_id, thread_ts)
                request: dict[str, Any] = {"original_parts": [asdict(p) for p in parts], "target_session": target_sess.session_id}
            else:
                target = Target("slack", channel_id, None)
                request = {
                    "destination": "new_thread",
                    "title": new_thread_title,
                    "model": desired_model,
                    "harness": "agy",
                    "template_session": source_sess.session_id,
                    "model_choice": route,
                    "original_parts": [asdict(p) for p in parts],
                }
                template_fn = getattr(bindings, "template", None)
                if callable(template_fn):
                    chan_tpl = template_fn(Target("slack", channel_id, None))
                    request["channel_binding"] = {
                        "target": asdict(chan_tpl.target),
                        "workspace": chan_tpl.workspace,
                    }
            request["caller_service"] = "dreaming-scheduled"
            delivery_id = Egress(store).send(
                source_sess.session_id,
                request_key,
                target,
                parts,
                mode="c2c",
                request=request,
                source_target=source_sess.target,
            )

        deadline = time.monotonic() + max(0.0, wait_seconds)
        row = store.delivery(delivery_id)
        while row["state"] not in ("delivered", "delivery_failed") and time.monotonic() < deadline:
            time.sleep(0.25)
            row = store.delivery(delivery_id)

        raw_req = row.get("request")
        if isinstance(raw_req, str):
            try:
                row_req = json.loads(raw_req)
            except ValueError:
                row_req = {}
        elif isinstance(raw_req, dict):
            row_req = raw_req
        else:
            row_req = {}

        resolved_thread = (row.get("target") or {}).get("thread") or thread_ts
        target_session_id = row_req.get("target_session") or target_session_id
        if resolved_thread:
            candidate_sid = target_session_id or f"slack:{DREAMING_TEAM_ID}:{channel_id}:{resolved_thread}"
            existing_sess = None
            get_session = getattr(store, "session", None)
            if callable(get_session):
                try:
                    existing_sess = get_session(candidate_sid)
                except KeyError:
                    existing_sess = None
            if existing_sess is not None and _session_matches_pin(existing_sess, desired_model):
                target_session_id = existing_sess.session_id
            else:
                pinned = pin_thread(resolved_thread)
                target_session_id = pinned.session_id

        return {
            "ok": row["state"] == "delivered",
            "dispatched": True,
            "request_key": request_key,
            "delivery_id": delivery_id,
            "delivery_state": row["state"],
            "target_item": row.get("target_item"),
            "thread_ts": resolved_thread,
            "thread_title": new_thread_title,
            "target_session": target_session_id,
            "model": desired_model,
            "fallback_harnesses": [],
        }
    finally:
        store.close()


def record_daily_run(
    runs_by_day: dict[str, Any] | None,
    day: str,
    entry: dict[str, Any],
    *,
    keep_days: int = 30,
) -> dict[str, list[dict[str, Any]]]:
    """Append or update one per-run Dreaming dispatch record under ``day`` and bound history."""
    cleaned: dict[str, list[dict[str, Any]]] = {}
    for k, v in (runs_by_day or {}).items():
        if isinstance(k, str) and isinstance(v, list):
            cleaned[k] = [dict(item) for item in v if isinstance(item, dict)]
    day_runs = cleaned.setdefault(day, [])
    dedup_key = entry.get("delivery_id") or entry.get("request_key")
    if dedup_key:
        for idx, existing in enumerate(day_runs):
            if (existing.get("delivery_id") or existing.get("request_key")) == dedup_key:
                day_runs[idx] = {**existing, **entry}
                break
        else:
            day_runs.append(dict(entry))
    else:
        day_runs.append(dict(entry))
    if keep_days > 0 and len(cleaned) > keep_days:
        for stale_day in sorted(cleaned)[:-keep_days]:
            cleaned.pop(stale_day, None)
    return cleaned


def _query_core_ro(sql: str, params: Sequence[Any] = (), *, db_path: Path | None = None, timeout: float = 3.0) -> list[sqlite3.Row] | None:
    """Execute one read-only Core SQLite query; return None if missing or unreadable."""
    target_db = CORE_DB if db_path is None else db_path
    if not target_db.is_file():
        return None
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=timeout)
        con.row_factory = sqlite3.Row
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            con.close()


def _day_epoch_bounds(day: str) -> tuple[float, float]:
    d0 = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ_SH)
    return d0.timestamp(), (d0 + timedelta(days=1)).timestamp()


def resolve_delivery_thread_session(delivery_id: str | None, *, db_path: Path | None = None) -> tuple[str | None, str | None]:
    """Read-only lookup of (thread_ts, target_session) from Core deliveries."""
    if not delivery_id:
        return None, None
    rows = _query_core_ro(
        "SELECT json_extract(target, '$.thread') AS thread_ts, "
        "json_extract(request, '$.target_session') AS target_session "
        "FROM deliveries WHERE delivery_id = ?",
        (delivery_id,),
        db_path=db_path,
    )
    return (rows[0]["thread_ts"] or None, rows[0]["target_session"] or None) if rows else (None, None)


def resolve_session_id_for_thread(
    thread_ts: str | None, *, channel_id: str = DREAMING_CHANNEL_ID, db_path: Path | None = None,
) -> str | None:
    """Resolve the real Core session_id for a #dreaming thread (supports legacy :main:thread: IDs)."""
    if not thread_ts:
        return None
    canonical = f"slack:{DREAMING_TEAM_ID}:{channel_id}:{thread_ts}"
    rows = _query_core_ro(
        "SELECT session_id FROM sessions "
        "WHERE json_extract(data, '$.target.platform') = 'slack' "
        "AND json_extract(data, '$.target.channel') = ? "
        "AND json_extract(data, '$.target.thread') = ? "
        "ORDER BY CASE WHEN session_id = ? THEN 0 ELSE 1 END LIMIT 1",
        (channel_id, thread_ts, canonical),
        db_path=db_path,
    )
    return rows[0]["session_id"] if rows else canonical


def resolve_day_lane_target(
    state_entry: dict[str, Any] | None,
    day: str,
    *,
    legacy_thread_ts: str | None = None,
    db_path: Path = CORE_DB,
) -> tuple[str | None, str | None]:
    """Resolve (thread_ts, session_id) for one Dreaming lane on ``day``."""
    st = state_entry or {}
    day_runs = (st.get("runs_by_day") or {}).get(day)
    if isinstance(day_runs, list) and day_runs:
        latest = day_runs[-1]
        th = latest.get("thread_ts")
        sid = latest.get("target_session")
        if (not th or not sid) and latest.get("delivery_id"):
            d_th, d_sid = resolve_delivery_thread_session(latest.get("delivery_id"), db_path=db_path)
            th = th or d_th
            sid = sid or d_sid
        if th and not sid:
            sid = resolve_session_id_for_thread(th, db_path=db_path)
        return th, sid

    dispatched_same_day = (
        st.get("last_dispatch_day") == day
        or str(st.get("last_dispatch_slot") or "").startswith(f"{day}:")
    )
    if dispatched_same_day:
        th = st.get("thread_ts")
        sid = st.get("last_target_session")
        if (not th or not sid) and st.get("last_delivery_id"):
            d_th, d_sid = resolve_delivery_thread_session(st.get("last_delivery_id"), db_path=db_path)
            th = th or d_th
            sid = sid or d_sid
        if th and not sid:
            sid = resolve_session_id_for_thread(th, db_path=db_path)
        return th, sid

    if day < PER_RUN_CUTOVER_DAY:
        th = st.get("thread_ts") or legacy_thread_ts
        if th:
            return th, resolve_session_id_for_thread(th, db_path=db_path)
    return None, None


def resolve_last_run_session(
    state_entry: dict[str, Any] | None,
    *,
    db_path: Path = CORE_DB,
) -> str | None:
    """Return the most recently dispatched session_id for overlap/busy checks."""
    st = state_entry or {}
    sid = st.get("last_target_session")
    if sid:
        return str(sid)
    th = st.get("thread_ts")
    if st.get("last_delivery_id"):
        d_th, d_sid = resolve_delivery_thread_session(st.get("last_delivery_id"), db_path=db_path)
        if d_sid:
            return d_sid
        th = th or d_th
    return resolve_session_id_for_thread(th, db_path=db_path) if th else None


# --- AGY quota pre-dispatch gate for scheduled Dreaming -------------------------------------
# Load the deployment-provided review implementation.
_QUOTA_GATE_DIR = Path(setting("quota_gate_directory"))
QUOTA_CATCHUP_DELAY_SECONDS = 600  # sampler cadence is 10 min; wait one fresh sample after reset
DREAMING_GATE_NOTE = "Scheduled Dreaming skipped before any Cortex turn was created (0 tokens); cursor unchanged."


def dreaming_quota_gate(model: str, *, harness: str = "agy", quota_path: Path | None = None) -> dict[str, Any]:
    """Evaluate the shared AGY quota gate for a pinned Dreaming model (fallback=off)."""
    if str(_QUOTA_GATE_DIR) not in sys.path:
        sys.path.insert(0, str(_QUOTA_GATE_DIR))
    import agy_quota_gate

    kwargs: dict[str, Any] = {"harness": harness, "model": model, "refusal_note": DREAMING_GATE_NOTE}
    if quota_path is not None:
        kwargs["quota_path"] = quota_path
    return agy_quota_gate.evaluate_capacity_gate(**kwargs)


def _reset_datetime(gate: dict[str, Any]) -> datetime | None:
    if str(_QUOTA_GATE_DIR) not in sys.path:
        sys.path.insert(0, str(_QUOTA_GATE_DIR))
    import agy_quota_gate

    parsed = agy_quota_gate.parse_reset_time(gate.get("resets_at"))
    return parsed.astimezone(TZ_SH) if parsed else None


def format_quota_skip_notice(gate: dict[str, Any], *, label: str, model: str, catchup_at: datetime | None) -> str:
    scope = "周" if gate.get("scope") == "weekly" else "5 小时"
    remaining = gate.get("remaining_percent")
    remaining_txt = f"{remaining:.1f}%" if isinstance(remaining, (int, float)) else "未知"
    reset = _reset_datetime(gate)
    reset_txt = reset.strftime("%Y-%m-%d %H:%M CST") if reset else "未知（采样未给出）"
    tail = (
        f"重置后约 {catchup_at.strftime('%m-%d %H:%M')} 自动补跑一次"
        if catchup_at
        else "下次定时 tick 自动重试"
    )
    return (
        f"⏸️ {label} Dreaming 今日跳过（未创建线程与任务，0 Token）：AGY {gate.get('family_label') or 'Gemini'} "
        f"{scope}额度剩余 {remaining_txt}（派发下限 0.5%），`{model}` 固定不降级；"
        f"额度 {reset_txt} 重置，{tail}，游标未推进。"
    )


def arm_quota_catchup(service: str, gate: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Arm one transient user timer that re-starts ``service`` shortly after the quota reset.

    Idempotent per service: re-arming replaces the previous transient timer. Transient
    timers do not survive a reboot; the regular daily timer remains the fallback.
    """
    reset = _reset_datetime(gate)
    if reset is None:
        return {"armed": False, "reason": "reset_time_unavailable"}
    now = datetime.now(TZ_SH)
    fire_at = max(reset, now) + timedelta(seconds=QUOTA_CATCHUP_DELAY_SECONDS)
    unit = f"{service.removesuffix('.service')}-quota-catchup"
    calendar = fire_at.strftime("%Y-%m-%d %H:%M:%S") + " Asia/Shanghai"
    out: dict[str, Any] = {"armed": False, "unit": f"{unit}.timer", "fire_at": fire_at.isoformat(timespec="seconds")}
    if dry_run:
        out["dry_run"] = True
        return out
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    subprocess.run(["systemctl", "--user", "stop", f"{unit}.timer"], env=env, capture_output=True, timeout=30)
    subprocess.run(["systemctl", "--user", "reset-failed", f"{unit}.timer", f"{unit}.service"],
                   env=env, capture_output=True, timeout=30)
    proc = subprocess.run(
        [
            "systemd-run", "--user", "--unit", unit, "--on-calendar", calendar,
            "--timer-property=AccuracySec=1s", "--collect",
            "--description", f"One-shot quota-reset catch-up for {service}",
            "/usr/bin/systemctl", "--user", "start", "--no-block", service,
        ],
        env=env, capture_output=True, text=True, timeout=30,
    )
    out["armed"] = proc.returncode == 0
    if proc.returncode != 0:
        out["error"] = (proc.stderr or proc.stdout or "").strip()[-400:]
    return out


def post_dreaming_display(*, text: str, request_key: str, thread_ts: str | None = None,
                          channel_id: str = DREAMING_CHANNEL_ID) -> dict[str, Any]:
    """Post a human-facing line to #dreaming (top-level when thread_ts is None) without waking any agent."""
    cfg = json.loads(CORTEX_CONFIG.read_text(encoding="utf-8"))
    from cortex.configuration import open_store
    from cortex.contracts import Part, Target
    from cortex.egress.service import Egress

    store = open_store(cfg)
    try:
        source = f"slack:{DREAMING_TEAM_ID}:{channel_id}:main"
        existing = store.db.execute(
            "SELECT delivery_id FROM deliveries WHERE source_session=? AND request_key=?", (source, request_key)
        ).fetchone()
        delivery_id = existing["delivery_id"] if existing else Egress(store).send(
            source, request_key, Target("slack", channel_id, thread_ts), (Part("text", text=text),),
            mode="display", source_target=Target("slack", channel_id, None),
        )
        deadline = time.monotonic() + 15
        row = store.delivery(delivery_id)
        while row["state"] not in ("delivered", "delivery_failed") and time.monotonic() < deadline:
            time.sleep(0.25)
            row = store.delivery(delivery_id)
        return {"delivery_id": delivery_id, "delivery_state": row["state"], "reused": bool(existing)}
    finally:
        store.close()


def skip_dreaming_for_quota(
    gate: dict[str, Any],
    *,
    project_key: str,
    label: str,
    model: str,
    day: str,
    catchup_service: str,
    thread_ts: str | None = None,
    dry_run: bool = False,
    catchup: dict[str, Any] | None = None,
    post_notice: bool = True,
    notice_request_key: str | None = None,
) -> dict[str, Any]:
    """0-token skip: optional visible line in #dreaming (top-level by default) + one-shot catch-up after reset.

    Pass ``catchup`` to reuse a timer already armed in the same tick (multi-project dispatcher)
    and ``post_notice=False`` when emitting a single consolidated channel notice across projects.
    """
    if catchup is None:
        catchup = arm_quota_catchup(catchup_service, gate, dry_run=dry_run)
    fire_at = datetime.fromisoformat(catchup["fire_at"]) if catchup.get("armed") or catchup.get("dry_run") else None
    notice = format_quota_skip_notice(gate, label=label, model=model, catchup_at=fire_at)
    result: dict[str, Any] = {
        "project": project_key,
        "dispatched": False,
        "skipped": gate.get("blocked_by") or "quota_exhausted",
        "resets_at": gate.get("resets_at"),
        "catchup": catchup,
        "notice": notice,
    }
    if dry_run or not post_notice:
        result["notice_delivery"] = None
        return result
    try:
        result["notice_delivery"] = post_dreaming_display(
            thread_ts=thread_ts,
            text=notice,
            request_key=notice_request_key or f"dreaming-quota-skip:{project_key}:{day}",
        )
    except Exception as exc:  # the skip itself must hold even if the notice cannot be queued
        result["notice_delivery"] = {"error": f"{exc.__class__.__name__}: {exc}"}
    return result


_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://([^)]+)\)")
_CORTEX_TAG_RE = re.compile(r"\[\[cortex:[^\]]+\]\]")
_ENTRY_TAIL_RE = re.compile(r"\s+#\d+\s+@\d+:\d+\s*$")
_document_entry = setting("document_entry", "")
_GIT_REVERT = r"git\s+-C\s+\S+\s+revert"
_DOCUMENT_ROLLBACK = (r"(?<![^\s`])(?:[^\s`]+/)?" + re.escape(_document_entry) + r"\s+rollback"
                      if _document_entry else "")
_ROLLBACK_PATTERNS = [_GIT_REVERT + r"\s+(?:--no-edit\s+)?[0-9a-f]{7,40}(?:\s+[0-9a-f]{7,40})*"]
if _DOCUMENT_ROLLBACK:
    _ROLLBACK_PATTERNS.append(_DOCUMENT_ROLLBACK + r"\s+--to\s+[^\s`]+")
_ROLLBACK_CMD_RE = re.compile("(" + "|".join(_ROLLBACK_PATTERNS) + ")")
_HEX40_RE = re.compile(r"\b([0-9a-f]{8})[0-9a-f]{32}\b")
_REVERT_FENCE_RE = re.compile(
    r"```(?:bash|sh)?\s*\n\s*" + _ROLLBACK_CMD_RE.pattern + r"[^\n]*\n```", re.M
)


def _clean_markdown_for_qq_card(raw_md: str, *, project_label: str = "") -> tuple[str, list[str]]:
    """Strip local-only file:// URIs, shorten 40-char SHAs in prose, and extract copyable rollback commands."""
    text = _CORTEX_TAG_RE.sub("", raw_md or "").strip()
    text = _ENTRY_TAIL_RE.sub("", text).strip()
    if project_label.lower() == setting("report_revert_label"):
        text = text.replace('git -C "$WT" revert', f"git -C {REPORT_REVERT_CHECKOUT} revert")
        text = text.replace("git -C <worktree> revert", f"git -C {REPORT_REVERT_CHECKOUT} revert")
    rollbacks = list(dict.fromkeys(m.group(1).strip().rstrip('`') for m in _ROLLBACK_CMD_RE.finditer(text)))
    text = _REVERT_FENCE_RE.sub("", text)
    text = _HEX40_RE.sub(r"\1", text)

    def _repl_link(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        if label.startswith("`") and label.endswith("`"):
            return label
        return f"`{label}`"

    text = _FILE_LINK_RE.sub(_repl_link, text)
    # Remove redundant top-level report heading if the project card already provides ## Title
    lines = text.splitlines()
    if lines and re.match(r"^(?:#{1,3}\s+|\*\*)Project Dreaming|^已完成\s+\*\*?" + re.escape(setting("document_completion_heading", "Document Dreaming")), lines[0]):
        if lines[0].startswith("#") or (lines[0].startswith("**") and lines[0].endswith("**")):
            lines = lines[1:]
            while lines and not lines[0].strip():
                lines.pop(0)
    # Normalize ### / #### headings inside project body to ### so hierarchy under ## Project is crisp
    norm_lines: list[str] = []
    for ln in lines:
        if ln.startswith("#### "):
            norm_lines.append("### " + ln[5:])
        elif ln.startswith("## "):
            norm_lines.append("### " + ln[3:])
        else:
            norm_lines.append(ln)
    return "\n".join(norm_lines).strip(), rollbacks


def _dreaming_sessions_busy(session_ids: list[str], *, db_path: Path | None = None) -> list[str]:
    if not session_ids:
        return []
    ph = ",".join("?" for _ in session_ids)
    rows = _query_core_ro(
        f"SELECT DISTINCT session_id FROM turns WHERE session_id IN ({ph}) AND state = 'running' "
        f"UNION SELECT DISTINCT session_id FROM inbox "
        f"WHERE session_id IN ({ph}) AND state IN ('preparing','queued','staged','processing')",
        [*session_ids, *session_ids],
        db_path=db_path,
        timeout=5.0,
    )
    return sorted(r["session_id"] for r in rows) if rows else []


def _dreaming_sessions_failed(session_ids: list[str], day: str, *, db_path: Path | None = None) -> dict[str, str]:
    """Return {session_id: reason} for #dreaming turns on `day` that ended without a deliverable."""
    if not session_ids:
        return {}
    ts_start, ts_end = _day_epoch_bounds(day)
    ph = ",".join("?" for _ in session_ids)
    rows = _query_core_ro(
        f"SELECT session_id, state, COALESCE(result, '') AS result FROM turns "
        f"WHERE session_id IN ({ph}) AND state IN ('failed', 'interrupted', 'cancelled') "
        f"AND started >= ? AND started < ? ORDER BY started ASC",
        [*session_ids, ts_start, ts_end],
        db_path=db_path,
        timeout=5.0,
    )
    out: dict[str, str] = {}
    for r in rows or ():
        m = re.search(r'"code":\s*"([^"]+)"', r["result"] or "")
        out[r["session_id"]] = f"{r['state']}: {m.group(1)}" if m else r["state"]
    return out


def _fetch_day_turn_outputs(session_ids: list[str], day: str, *, db_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Fetch the latest delivered turn reply on `day` (Asia/Shanghai) for each #dreaming session."""
    if not session_ids:
        return {}
    ts_start, ts_end = _day_epoch_bounds(day)
    ph = ",".join("?" for _ in session_ids)
    rows = _query_core_ro(
        f"SELECT delivery_id, source_session, request_key, created, json_extract(parts, '$[0].text') AS body "
        f"FROM deliveries WHERE source_session IN ({ph}) AND request_key LIKE 'turn:%' "
        f"AND state = 'delivered' AND created >= ? AND created < ? ORDER BY created ASC",
        [*session_ids, ts_start, ts_end],
        db_path=db_path,
        timeout=5.0,
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows or ():
        if body := (r["body"] or "").strip():
            out[r["source_session"]] = {
                "delivery_id": r["delivery_id"],
                "turn_request_key": r["request_key"],
                "created_at": datetime.fromtimestamp(r["created"], tz=TZ_SH).isoformat(timespec="seconds"),
                "body": body,
            }
    return out


def save_dream_report(
    project_key: str,
    report_md: str,
    *,
    day: str | None = None,
    head: str | None = None,
    prev_head: str | None = None,
    thread_ts: str | None = None,
    target_session: str | None = None,
) -> Path:
    """Persist the <=25-line 3-section report atomically alongside mark-complete so stream drops never lose conclusions."""
    target_day = day or now_sh().date().isoformat()
    DREAM_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DREAM_REPORTS_DIR / f"{target_day}-{project_key}.json"
    payload: dict[str, Any] = {
        "day": target_day,
        "project": project_key,
        "head": head,
        "prev_head": prev_head,
        "saved_at": now_sh().isoformat(timespec="seconds"),
        "body": (report_md or "").strip(),
    }
    if thread_ts:
        payload["thread_ts"] = thread_ts
    if target_session:
        payload["target_session"] = target_session
    atomic_write_json(out_path, payload)
    return out_path


def load_dream_report(project_key: str, day: str) -> dict[str, Any] | None:
    path = DREAM_REPORTS_DIR / f"{day}-{project_key}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and (data.get("body") or "").strip():
            return data
    except Exception:
        return None
    return None


def _backfill_slack_dreaming_thread(thread_ts: str, body_md: str, *, project_key: str, day: str) -> str | None:
    """Post persisted report (mode=display, 0 wakeup) to #dreaming thread if final turn stream dropped after mark-complete."""
    cfg = json.loads(CORTEX_CONFIG.read_text(encoding="utf-8"))

    from cortex.configuration import open_store
    from cortex.contracts import Part, Target
    from cortex.egress.service import Egress

    rk = f"dream-slack-backfill:{project_key}:{day}"
    source_session_id = f"slack:{DREAMING_TEAM_ID}:{DREAMING_CHANNEL_ID}:main"
    store = open_store(cfg)
    try:
        existing = store.db.execute(
            "SELECT delivery_id FROM deliveries WHERE source_session=? AND request_key=?",
            (source_session_id, rk),
        ).fetchone()
        if existing:
            return existing["delivery_id"]
        part = Part("text", text=body_md)
        return Egress(store).send(
            source_session_id,
            rk,
            Target("slack", DREAMING_CHANNEL_ID, thread_ts),
            (part,),
            mode="display",
            request={"original_parts": [asdict(part)]},
        )
    finally:
        store.close()


def _prune_old_qq_render_dirs(keep_days: int = 14) -> None:
    if not QQ_IMAGE_DELIVERY_ROOT.is_dir():
        return
    cutoff = time.time() - keep_days * 86400
    for child in QQ_IMAGE_DELIVERY_ROOT.glob("dream-daily-*"):
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _send_qq_display_parts(
    *,
    qq_group: str,
    day: str,
    image_pages: list[Path],
    summary_text: str,
    revision_suffix: str = "",
    wait_seconds: float = 60.0,
) -> dict[str, Any]:
    cfg = json.loads(CORTEX_CONFIG.read_text(encoding="utf-8"))

    from cortex.configuration import open_store
    from cortex.contracts import Part, Target
    from cortex.egress.service import Egress

    store = open_store(cfg)
    try:
        source_session_id = f"slack:{DREAMING_TEAM_ID}:{DREAMING_CHANNEL_ID}:main"
        target = Target("qq", str(qq_group), None)
        egress = Egress(store)
        rev_tag = f":{revision_suffix}" if revision_suffix else ""
        turn_bucket = f"dream-qq-digest-{day}{rev_tag}"
        page_receipts: list[dict[str, Any]] = []

        def _wait_delivery(did: str) -> dict[str, Any]:
            deadline = time.monotonic() + max(5.0, wait_seconds)
            row = store.delivery(did)
            while row["state"] not in ("delivered", "delivery_failed") and time.monotonic() < deadline:
                time.sleep(0.4)
                row = store.delivery(did)
            if row["state"] != "delivered":
                raise RuntimeError(f"QQ delivery {did} ended in state={row['state']} error={row.get('error')}")
            return row

        for idx, page_path in enumerate(image_pages, 1):
            rk = f"dream-qq:{qq_group}:{day}{rev_tag}:page:{idx}"
            existing = store.db.execute(
                "SELECT delivery_id FROM deliveries WHERE source_session=? AND request_key=?",
                (source_session_id, rk),
            ).fetchone()
            if existing:
                did = existing["delivery_id"]
            else:
                part = Part("image", path=str(page_path.resolve()), name=page_path.name, source="cortex:md_img")
                did = egress.send(
                    source_session_id,
                    rk,
                    target,
                    (part,),
                    mode="display",
                    request={"original_parts": [asdict(part)], "source_turn_id": turn_bucket},
                )
            row = _wait_delivery(did)
            page_receipts.append({"page": idx, "delivery_id": did, "state": row["state"], "path": str(page_path)})

        sum_rk = f"dream-qq:{qq_group}:{day}{rev_tag}:summary"
        existing_sum = store.db.execute(
            "SELECT delivery_id FROM deliveries WHERE source_session=? AND request_key=?",
            (source_session_id, sum_rk),
        ).fetchone()
        if existing_sum:
            sum_did = existing_sum["delivery_id"]
        else:
            tpart = Part("text", text=summary_text)
            sum_did = egress.send(
                source_session_id,
                sum_rk,
                target,
                (tpart,),
                mode="display",
                request={"original_parts": [asdict(tpart)], "source_turn_id": turn_bucket},
            )
        sum_row = _wait_delivery(sum_did)
        return {
            "qq_group": str(qq_group),
            "pages_delivered": page_receipts,
            "summary_delivery": {"delivery_id": sum_did, "state": sum_row["state"]},
        }
    finally:
        store.close()


def build_and_publish_daily_qq_report(
    *,
    day: str,
    lanes: list[dict[str, Any]],
    stage2_by_project: dict[str, list[dict[str, Any]]] | None = None,
    stage2_loader: Any = None,
    qq_group: str = DEFAULT_REPORT_QQ_GROUP,
    wait_pending_seconds: float = 1200.0,
    revision_suffix: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Wait for active #dreaming turns (Stage 1 + dynamically discovered Stage 2), compile digest, send to configured QQ destination."""
    stage2_map: dict[str, list[dict[str, Any]]] = dict(stage2_loader() if callable(stage2_loader) else (stage2_by_project or {}))
    session_ids = [ln["session_id"] for ln in lanes if ln.get("session_id")]

    def _collect_all_sids() -> list[str]:
        s2_sids = [
            str(u["target_session"])
            for units in stage2_map.values()
            for u in units
            if isinstance(u, dict) and u.get("target_session")
        ]
        return list(dict.fromkeys([*session_ids, *s2_sids]))

    all_sids = _collect_all_sids()
    if wait_pending_seconds > 0 and not dry_run:
        deadline = time.monotonic() + wait_pending_seconds
        busy = _dreaming_sessions_busy(all_sids)
        while time.monotonic() < deadline:
            if not busy:
                if callable(stage2_loader):
                    stage2_map = dict(stage2_loader())
                    new_all = _collect_all_sids()
                    if set(new_all) != set(all_sids):
                        all_sids = new_all
                        busy = _dreaming_sessions_busy(all_sids)
                        if busy:
                            continue
                break
            time.sleep(12.0)
            if callable(stage2_loader):
                stage2_map = dict(stage2_loader())
                all_sids = _collect_all_sids()
            busy = _dreaming_sessions_busy(all_sids)
    else:
        busy = _dreaming_sessions_busy(all_sids)

    outputs = _fetch_day_turn_outputs(all_sids, day)
    failed = _dreaming_sessions_failed(all_sids, day)
    active_cards: list[tuple[str, str]] = []
    skipped_labels: list[str] = []
    pending_labels: list[str] = []
    failed_labels: list[tuple[str, str, bool, str]] = []
    all_rollbacks: list[str] = []

    def _format_stage2_section(proj_key: str, label: str) -> tuple[str, list[str], bool, list[str]]:
        units = stage2_map.get(proj_key) or []
        if not units:
            return "", [], False, []
        lines_s2: list[str] = ["### Stage 2 隔离重构"]
        rbs_s2: list[str] = []
        any_busy = False
        s2_failures: list[str] = []
        for u in units:
            uid = str(u.get("unit_id") or "unit")
            st = str(u.get("status") or "dispatched")
            usid = u.get("target_session")
            summary_raw = str(u.get("summary") or "").strip()
            if not summary_raw and usid and usid in outputs:
                summary_raw = outputs[usid]["body"]
            if summary_raw:
                clean_u, u_rbs = _clean_markdown_for_qq_card(summary_raw, project_label=label)
                rbs_s2.extend(u_rbs)
                first_line = next((ln.strip() for ln in clean_u.splitlines() if ln.strip()), clean_u[:180])
                lines_s2.append(f"- **`{uid}`** (`{st}`)：{first_line[:220]}")
            elif usid and usid in busy:
                any_busy = True
                lines_s2.append(f"- **`{uid}`** (`running`)：隔离重构仍在执行中")
            elif usid and usid in failed:
                s2_failures.append(f"{uid}:{failed[usid]}")
                lines_s2.append(f"- **`{uid}`** (`failed`)：{failed[usid]}")
            elif st == "dispatched" and usid and usid not in busy:
                s2_failures.append(f"{uid}:missing_receipt")
                lines_s2.append(f"- **`{uid}`** (`missing_receipt`)：线程已结束但未登记完成回执")
            else:
                lines_s2.append(f"- **`{uid}`** (`{st}`)：{u.get('title') or ''}")
        return "\n".join(lines_s2), rbs_s2, any_busy, s2_failures

    for ln in lanes:
        label = ln["label"]
        proj_key = ln.get("project") or label.lower()
        sid = ln.get("session_id")
        saved_rep = load_dream_report(proj_key, day)
        s2_md, s2_rbs, s2_busy, s2_fails = _format_stage2_section(proj_key, label)
        for rb in s2_rbs:
            if rb not in all_rollbacks:
                all_rollbacks.append(rb)
        if sid and sid in outputs and not ln.get("saved_report_only"):
            cleaned_md, rbs = _clean_markdown_for_qq_card(outputs[sid]["body"], project_label=label)
            if s2_md:
                cleaned_md = cleaned_md + "\n\n" + s2_md
            active_cards.append((label, cleaned_md))
            for rb in rbs:
                if rb not in all_rollbacks:
                    all_rollbacks.append(rb)
        elif saved_rep:
            cleaned_md, rbs = _clean_markdown_for_qq_card(saved_rep["body"], project_label=label)
            if s2_md:
                cleaned_md = cleaned_md + "\n\n" + s2_md
            active_cards.append((label, cleaned_md))
            for rb in rbs:
                if rb not in all_rollbacks:
                    all_rollbacks.append(rb)
            backfill_ts = ln.get("thread_ts") or saved_rep.get("thread_ts")
            if not dry_run and backfill_ts and sid not in outputs:
                try:
                    _backfill_slack_dreaming_thread(
                        str(backfill_ts),
                        saved_rep["body"],
                        project_key=proj_key,
                        day=day,
                    )
                except Exception:
                    pass
        elif s2_md:
            active_cards.append((label, s2_md))
        elif sid and sid in busy:
            pending_labels.append(label)
        elif sid and sid in failed:
            failed_labels.append((
                label,
                failed[sid],
                bool(ln.get("cursor_advanced_today")),
                str(ln.get("head_short") or ""),
            ))
        else:
            skipped_labels.append(label)
        if s2_busy and label not in pending_labels:
            pending_labels.append(f"{label}(Stage2)")
        if s2_fails:
            failed_labels.append((f"{label}(Stage2)", "; ".join(s2_fails), False, ""))

    title = f"Project Dreaming 巡检日报 · {day}"
    md_parts: list[str] = [
        f"> **今日自回收概览（`{day}`）**",
        f"> - **深度巡检与压缩**：" + ("、".join(f"**{lbl}**" for lbl, _ in active_cards) if active_cards else "无"),
        f"> - **无新演进 `0-Token` 静默跳过**：" + ("、".join(f"`{lbl}`" for lbl in skipped_labels) if skipped_labels else "无"),
    ]
    if pending_labels:
        md_parts.append(f"> - **仍在运行未截稿**：" + "、".join(f"`{lbl}`" for lbl in pending_labels))
    if failed_labels:
        md_parts.append(f"> - **执行异常需关注**：" + "、".join(f"`{lbl}`" for lbl, *_ in failed_labels))
    md_parts.append("")

    for idx, (label, body_md) in enumerate(active_cards):
        if idx > 0:
            md_parts.extend(["---", ""])
        md_parts.append(f"## {label}")
        md_parts.append("")
        md_parts.append(body_md)
        md_parts.append("")

    if failed_labels:
        if active_cards:
            md_parts.extend(["---", ""])
        md_parts.extend(["## 异常与续跑状态", ""])
        for lbl, reason, adv, head_s in failed_labels:
            if adv:
                h_note = f"（游标 `{head_s}`）" if head_s else ""
                md_parts.append(
                    f"- **{lbl}**：`{reason}` — 代码落地与游标推进已完成{h_note}，但最终汇报流中断且未登记 `--summary-file` 摘要。"
                )
            else:
                md_parts.append(
                    f"- **{lbl}**：`{reason}` — 轮次在 `mark-complete` 前中断，游标未推进，下一周期将从原游标自动续跑覆盖。"
                )
        md_parts.append("")

    compiled_md = "\n".join(md_parts).strip() + "\n"

    # Build concise plain-text companion message (or sole message if 100% idle day)
    if not active_cards and not pending_labels and not failed_labels:
        summary_text = (
            f"【Project Dreaming 日报 · {day}】\n"
            f"今日全部 {len(skipped_labels)} 个仓库（{' / '.join(skipped_labels)}）均无新提交或缓冲线索，已 0-Token 静默跳过。"
        )
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "day": day,
                "mode": "idle_text_only",
                "summary_text": summary_text,
                "active_projects": [],
                "skipped_projects": skipped_labels,
            }
        receipt = _send_qq_display_parts(
            qq_group=qq_group,
            day=day,
            image_pages=[],
            summary_text=summary_text,
            revision_suffix=revision_suffix,
        )
        return {"ok": True, "day": day, "mode": "idle_text_only", "receipt": receipt}

    summary_lines = [
        f"【Project Dreaming 日报 · {day}】已巡检压缩：{'、'.join(lbl for lbl, _ in active_cards) or '无'}"
        + (f"（0-Token 跳过：{'、'.join(skipped_labels)}）" if skipped_labels else "")
        + "；详情见上方卡片。"
    ]
    if failed_labels:
        summary_lines.append(
            "异常状态："
            + "；".join(
                f"{lbl}（{'已落地改动但缺结论卡' if adv else '游标未动下轮自动续跑'}：{reason}）"
                for lbl, reason, adv, _ in failed_labels
            )
        )
    if all_rollbacks:
        summary_lines.append("可复制回滚入口：")
        for rb in all_rollbacks[:5]:
            summary_lines.append(f"- {rb}")
    summary_text = "\n".join(summary_lines)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "day": day,
            "active_projects": [lbl for lbl, _ in active_cards],
            "skipped_projects": skipped_labels,
            "report_chars": len(compiled_md),
            "summary_text": summary_text,
            "markdown_preview": compiled_md,
        }

    out_dir = QQ_IMAGE_DELIVERY_ROOT / f"dream-daily-{day}"
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "report.md"
    md_path.write_text(compiled_md, encoding="utf-8")

    _prune_old_qq_render_dirs(keep_days=14)
    render_dir = out_dir / "pages"
    if render_dir.exists():
        shutil.rmtree(render_dir)
    render_dir.mkdir(parents=True, exist_ok=True)

    renderer = _markdown_renderer()
    if not renderer:
        raise RuntimeError("md-render not found on PATH")
    cp = subprocess.run(
        [renderer, "render", "--title", title, "-o", str(render_dir), str(md_path)],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if cp.returncode != 0:
        raise RuntimeError(f"md-render failed (rc={cp.returncode}): {cp.stderr or cp.stdout}")

    manifest_path = render_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pages = [render_dir / p["name"] for p in (manifest.get("pages") or []) if (render_dir / p["name"]).is_file()]
    else:
        pages = sorted(render_dir.glob("*.png"))
    if not pages:
        raise RuntimeError(f"No PNG pages produced in {render_dir}")

    receipt = _send_qq_display_parts(
        qq_group=qq_group,
        day=day,
        image_pages=pages,
        summary_text=summary_text,
        revision_suffix=revision_suffix,
    )
    return {
        "ok": True,
        "day": day,
        "mode": "markdown_images_plus_summary",
        "active_projects": [lbl for lbl, _ in active_cards],
        "skipped_projects": skipped_labels,
        "page_count": len(pages),
        "report_md_path": str(md_path),
        "receipt": receipt,
    }
