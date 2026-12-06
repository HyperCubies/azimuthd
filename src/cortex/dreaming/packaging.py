from __future__ import annotations

from .deployment import render_prompt, setting
from ..files import atomic_write_json

PROJECT_ENTRY = setting("project_entry")

from collections import Counter
from datetime import timedelta
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any

from . import incremental as _inc
from .incremental import (
    _deleted_files_since,
    _sha256_file,
    _sha256_text,
    _untracked_bin_changes,
    is_verdict_active,
    load_verdicts,
    now_sh,
    scan_incremental_twins,
)

# ---------------------------------------------------------------------------
# 5. Repo map, candidate synthesis and on-disk observation packs
# ---------------------------------------------------------------------------

def build_repo_map(
    inspect_root: Path | None,
    *,
    verdicts: dict[str, Any],
    active_worktrees: list[str],
    running_turns: list[str],
    max_bytes: int | None = None,
) -> str:
    """0-LLM live map of active docs, worktrees, and verdicts so fresh threads skip cold-start re-reads."""
    lines: list[str] = []
    if inspect_root and inspect_root.is_dir():
        docs_dir = inspect_root / "docs"
        doc_rows: list[tuple[int, str, int, str]] = []
        if docs_dir.is_dir():
            for mp in sorted(docs_dir.rglob("*.md")):
                if ".git" in mp.parts or "archive" in mp.parts or mp.is_symlink():
                    continue
                try:
                    raw = mp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                loc = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
                title = ""
                for ln in raw.splitlines()[:8]:
                    s = ln.strip()
                    if s.startswith("#"):
                        title = s.lstrip("#").strip()[:48]
                        break
                rel = str(mp.relative_to(inspect_root))
                doc_rows.append((loc, rel, loc, title))
        doc_rows.sort(key=lambda x: (-x[0], x[1]))
        if doc_rows:
            lines.append("活跃文档（按行数排序）：")
            for _, rel, loc, title in doc_rows:
                suffix = f" — {title}" if title else ""
                lines.append(f"- `{rel}` ({loc}L){suffix}")

    if active_worktrees:
        wt_items = ", ".join(active_worktrees)
        lines.append(f"活跃 Worktrees（避让）：{wt_items}")
    if running_turns:
        lines.append(f"在途工作线程数：{len(running_turns)}（避让在改文件）")

    entries = verdicts.get("entries") or {}
    if entries:
        counts = Counter(str(v.get("status") or "other") for v in entries.values())
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        lines.append(f"已登记裁决账本（{len(entries)} 条：{summary}）")
        notable = [
            (k, v) for k, v in sorted(entries.items())
            if v.get("status") in ("deferred_active", "accepted_keep")
        ]
        for k, v in notable:
            lines.append(f"  * [{v.get('status')}] `{k}`: {str(v.get('reason') or '')[:60]}")

    if max_bytes is None:
        return "\n".join(lines) or "（无额外仓库活地图条目）"

    out_lines: list[str] = []
    used = 0
    for ln in lines:
        b = len((ln + "\n").encode("utf-8"))
        if used + b > max_bytes - 40:
            out_lines.append("...（已截断，全量见 obs.json）")
            break
        out_lines.append(ln)
        used += b
    return "\n".join(out_lines) if out_lines else "（无额外仓库活地图条目）"


def build_incremental_package(
    *,
    project: str,
    day: str,
    mode: str,
    inspect_root: Path | None,
    since_rev: str | None,
    last_dreamed_at: str | None,
    raw_pain_and_entropy: dict[str, Any],
    active_worktrees: list[str],
    running_turns: list[str],
    session_deltas: dict[str, Any] | None,
    pending_marks: list[dict[str, Any]],
    storage_delta: dict[str, Any] | None = None,
    persist_cache: bool = True,
) -> dict[str, Any]:
    """Synthesize mode-scoped, verdict-filtered candidates, repo-map, and compact delta table."""
    verdicts = load_verdicts(project)
    v_entries = verdicts["entries"]
    wt_set = set(active_worktrees)

    ent = (raw_pain_and_entropy or {}).get("entropy_and_diff_scan") or {}
    pain = (raw_pain_and_entropy or {}).get("daytime_worker_friction_24h") or {}
    diff_nb = ent.get("diff_neighborhood") or {}
    changed_paths = {str(it["path"]) for it in (diff_nb.get("changed_files") or []) if isinstance(it, dict) and it.get("path")}
    deleted_paths: set[str] = set()
    if inspect_root and inspect_root.is_dir():
        changed_paths |= _untracked_bin_changes(inspect_root, last_dreamed_at)
        deleted_paths = _deleted_files_since(inspect_root, since_rev)

    # Identify deferred_active verdicts whose bound worktree has vanished so delta mode re-surfaces them.
    unfrozen_deferred: dict[str, dict[str, Any]] = {}
    unfrozen_paths: set[str] = set()
    for vk, ventry in v_entries.items():
        if ventry.get("status") != "deferred_active":
            continue
        bound_wts = {str(w) for w in (ventry.get("worktrees") or []) if str(w)}
        if not bound_wts or not _inc._worktrees_still_present(bound_wts, wt_set):
            unfrozen_deferred[vk] = ventry
            if vk.startswith("twin:"):
                for side in vk[5:].split("|"):
                    p = side.split("::", 1)[0].strip()
                    if p:
                        unfrozen_paths.add(p)
            elif ":" in vk:
                p = vk.split(":", 1)[1].strip()
                if p:
                    unfrozen_paths.add(p)

    effective_changed = changed_paths | unfrozen_paths

    ast_scan: dict[str, Any] = {}
    if inspect_root and inspect_root.is_dir():
        ast_scan = scan_incremental_twins(
            project, inspect_root, effective_changed, mode=mode, persist_cache=persist_cache,
        )

    raw_candidates: list[dict[str, Any]] = []
    filtered_out: list[dict[str, Any]] = []

    def _consider(cand: dict[str, Any], *, current_reads: int | None = None, bypass_verdict: bool = False) -> None:
        if bypass_verdict:
            raw_candidates.append(cand)
            return
        entry = v_entries.get(cand["key"])
        suppressed, why = is_verdict_active(
            entry,
            current_fingerprint=cand["fingerprint"],
            active_worktrees=wt_set,
            current_reads=current_reads,
        )
        if suppressed:
            filtered_out.append({"key": cand["key"], "kind": cand["kind"], "suppressed_by": why})
        else:
            if entry is not None:
                cand = {**cand, "reentered_reason": why}
            raw_candidates.append(cand)

    # 1. Explicit marks (always included)
    for m in pending_marks:
        _consider({
            "kind": f"mark:{m.get('kind', 'note')}",
            "key": f"mark:{m.get('id')}",
            "fingerprint": "-",
            "target": str(m.get("path") or "-"),
            "signal": str(m.get("note") or "")[:90],
        }, bypass_verdict=True)

    # 2. Mode-scoped AST twins (deduped across diff_twins / diverged / exact)
    seen_twin_keys: set[str] = set()
    ordered_twins = [
        *(ast_scan.get("diff_neighborhood_twins") or []),
        *(ast_scan.get("diverged_twin_pairs") or []),
        *(ast_scan.get("exact_clone_pairs") or []),
    ]
    for tp in ordered_twins:
        k = tp["key"]
        if k in seen_twin_keys:
            continue
        seen_twin_keys.add(k)
        kind = "twin_diverged" if tp["jaccard"] <= 0.92 else "twin_clone"
        diff_tag = "+diff " if tp["touches_diff_neighborhood"] else ""
        delta_toks = ""
        if tp["only_in_lhs"] or tp["only_in_rhs"]:
            delta_toks = f" lhs+={tp['only_in_lhs'][:2]} rhs+={tp['only_in_rhs'][:2]}"
        _consider({
            "kind": kind,
            "key": k,
            "fingerprint": tp["fingerprint"],
            "target": f"{tp['lhs']} <-> {tp['rhs']}",
            "signal": f"{diff_tag}J={tp['jaccard']}{delta_toks}",
            "detail": tp,
        })

    # 3. Bloated touched docs & code in current diff
    for bdoc in diff_nb.get("bloated_touched_docs") or []:
        rel = str(bdoc.get("path") or "")
        fp = _sha256_file(inspect_root / rel) if inspect_root and rel else "unknown"
        _consider({
            "kind": "bloated_doc",
            "key": f"bloated_doc:{rel}",
            "fingerprint": fp,
            "target": rel,
            "signal": f"touched {bdoc.get('loc')}L / {bdoc.get('bytes')}B",
        })
    for bcode in diff_nb.get("bloated_touched_code") or []:
        rel = str(bcode.get("path") or "")
        fp = _sha256_file(inspect_root / rel) if inspect_root and rel else "unknown"
        _consider({
            "kind": "bloated_code",
            "key": f"bloated_code:{rel}",
            "fingerprint": fp,
            "target": rel,
            "signal": f"touched {bcode.get('loc')}L",
        })

    # 4. Docs dead paths & retired refs (delta: touched docs OR broken by deleted files; weekly: all)
    docs_snr = ent.get("docs_snr") or {}
    for dsample in docs_snr.get("dead_code_path_samples") or []:
        rel = str(dsample.get("doc") or "")
        missing = list(dsample.get("missing_paths") or [])
        broken_by_del = bool(deleted_paths and any(mp in deleted_paths for mp in missing))
        if mode == "delta" and rel not in effective_changed and not broken_by_del:
            continue
        fp = _sha256_file(inspect_root / rel) if inspect_root and rel else _sha256_text(",".join(missing))
        _consider({
            "kind": "doc_dead_path",
            "key": f"doc_dead_path:{rel}",
            "fingerprint": fp,
            "target": rel,
            "signal": f"missing={missing[:3]}",
        })
    if mode == "weekly_sweep":
        for rsample in docs_snr.get("retired_ref_samples") or []:
            rel = str(rsample.get("doc") or "")
            fp = _sha256_file(inspect_root / rel) if inspect_root and rel else "unknown"
            _consider({
                "kind": "doc_retired_ref",
                "key": f"doc_retired_ref:{rel}",
                "fingerprint": fp,
                "target": rel,
                "signal": f"retired={rsample.get('retired_terms', [])[:4]}",
            })

    # 5. Unreferenced / zombie modules (delta: touched in diff; weekly: all; strictly filtered via verdicts.json)
    for zm in ent.get("unreferenced_or_zombie_modules") or []:
        mod_rel = str(zm.get("module") or "")
        if not mod_rel:
            continue
        if mode == "delta" and mod_rel not in effective_changed:
            continue
        fp = _sha256_file(inspect_root / mod_rel) if inspect_root else "unknown"
        _consider({
            "kind": "zombie_module",
            "key": f"zombie:{mod_rel}",
            "fingerprint": fp,
            "target": mod_rel,
            "signal": f"{zm.get('status')} ({zm.get('bytes')}B, tests={zm.get('test_refs')})",
        })

    # 6. Daytime worker pain (verdict-filtered + 2x worsening auto-invalidation; skip missing/scratch paths)
    dw_prefix = (os.path.normpath(str(inspect_root / "data-workspace")) + "/") if inspect_root else ""

    def _is_live_repo_target(fpath: str, item: dict[str, Any]) -> bool:
        if not fpath or item.get("current_loc") is None:
            return False
        norm_f = os.path.normpath(fpath)
        if dw_prefix and norm_f.startswith(dw_prefix):
            return False
        return Path(fpath).is_file()

    live_pain_docs = [
        wdoc for wdoc in (pain.get("wasted_or_bloated_doc_reads") or [])
        if _is_live_repo_target(str(wdoc.get("file") or ""), wdoc)
    ]
    for wdoc in live_pain_docs[:6]:
        fpath = str(wdoc.get("file") or "")
        reads = int(wdoc.get("total_reads") or 0)
        if reads < 2 and not wdoc.get("is_oversized_gt16kb"):
            continue
        fp = _sha256_file(Path(fpath))
        _consider({
            "kind": "pain_doc",
            "key": f"pain:{fpath}",
            "fingerprint": fp,
            "target": fpath,
            "signal": f"{reads} reads / 0 edits ({wdoc.get('current_loc')}L)",
        }, current_reads=reads)
    live_pain_code = [
        cdoc for cdoc in (pain.get("top_sliced_code_hotspots") or [])
        if _is_live_repo_target(str(cdoc.get("file") or ""), cdoc)
    ]
    for cdoc in live_pain_code[:5]:
        fpath = str(cdoc.get("file") or "")
        reads = int(cdoc.get("total_reads") or 0)
        msess = int(cdoc.get("multi_chunk_sessions") or 0)
        if msess < 2 and reads < 6:
            continue
        fp = _sha256_file(Path(fpath))
        _consider({
            "kind": "pain_code",
            "key": f"pain:{fpath}",
            "fingerprint": fp,
            "target": fpath,
            "signal": f"{reads} reads ({msess} multi-chunk sess, {cdoc.get('current_loc')}L)",
        }, current_reads=reads)

    # 7. Storage-Infra delta alerts & blockers
    if storage_delta:
        for da in storage_delta.get("disk_alerts") or []:
            _consider({
                "kind": "storage_disk_alert",
                "key": f"storage_disk:{da.get('mount')}",
                "fingerprint": str(da.get("reason")),
                "target": str(da.get("mount")),
                "signal": f"{da.get('reason')} (free={da.get('free_pct')}%)",
            }, bypass_verdict=True)
        for se in storage_delta.get("sweep_errors") or []:
            _consider({
                "kind": "storage_sweep_error",
                "key": f"storage_err:{se.get('step')}",
                "fingerprint": _sha256_text(str(se.get("error")), 12),
                "target": str(se.get("step")),
                "signal": str(se.get("error"))[:90],
            }, bypass_verdict=True)
        for sb in storage_delta.get("active_blockers") or []:
            sz_txt = (
                f"{round(sb['bytes'] / (1024**2), 1)} MiB"
                if sb.get("bytes") is not None
                else f"du:{sb.get('size_status', 'unknown')}"
            )
            _consider({
                "kind": "storage_blocker",
                "key": sb["key"],
                "fingerprint": sb["fingerprint"],
                "target": sb["target"],
                "signal": f"{sb['reason']} ({sz_txt})",
            }, bypass_verdict=True)  # already filtered by collect_storage_delta

    # 8. Any unfrozen deferred_active verdict not already re-emitted by scanners above
    emitted_keys = {c["key"] for c in raw_candidates} | {f["key"] for f in filtered_out}
    for vk, ventry in sorted(unfrozen_deferred.items()):
        if vk in emitted_keys:
            continue
        target = vk.split(":", 1)[1] if ":" in vk else vk
        raw_candidates.append({
            "kind": "deferred_unfrozen",
            "key": vk,
            "fingerprint": str(ventry.get("fingerprint") or "-"),
            "target": target,
            "signal": f"worktree 已消失解冻（{str(ventry.get('reason') or '')[:55]}）",
            "reentered_reason": "worktree_cleared",
        })

    # Assign sequential short IDs C1..Cn
    candidates = [{**c, "id": f"C{idx}"} for idx, c in enumerate(raw_candidates, 1)]
    repo_map = build_repo_map(
        inspect_root,
        verdicts=verdicts,
        active_worktrees=active_worktrees,
        running_turns=running_turns,
    )

    return {
        "mode": mode,
        "day": day,
        "project": project,
        "ast_cache": {
            "hits": ast_scan.get("cache_hits", 0),
            "misses": ast_scan.get("cache_misses", 0),
            "indexed_files": ast_scan.get("indexed_files", 0),
            "indexed_functions": ast_scan.get("indexed_functions", 0),
        },
        "changed_file_count": len(changed_paths),
        "changed_files": sorted(changed_paths)[:25],
        "candidate_counts": {
            "active": len(candidates),
            "filtered_by_verdict": len(filtered_out),
            "session_deltas": int((session_deltas or {}).get("total_count") or 0),
        },
        "candidates": candidates,
        "filtered_out": filtered_out,
        "repo_map": repo_map,
        "active_worktree_count": len(active_worktrees),
    }


def observation_path(day: str, project: str, *, run_key: str | None = None) -> Path:
    parent = _inc.RUNS_ROOT / day / project
    if run_key:
        # Existing day/project files remain readable; every new dispatch keeps
        # its own snapshot, even when the afternoon tick or a forced run follows.
        parent = parent / run_key.replace(":", "-")
    return (parent / "obs.json").absolute()


def observation_slice(payload: dict, section: str):
    inc = payload.get("incremental") or {}
    return {
        "all": lambda: payload,
        "candidates": lambda: inc.get("candidates", []),
        "sessions": lambda: payload.get("owner_deltas", payload.get("session_deltas", {})),
        "map": lambda: inc.get("repo_map", ""),
        "misc-repos": lambda: payload.get("misc_repos", []),
        "cross-thread": lambda: payload.get("cross_thread_digest_24h"),
    }[section]()


SCHEDULED_CONTRACT = setting("scheduled_contract", "the deployment’s scheduled Dreaming contract")


def project_summary(inc: dict, obs_path: Path, *, dry_run: bool) -> list[str]:
    import shlex
    candidates = inc.get("candidates") or []
    counts = inc.get("candidate_counts") or {}
    kinds = Counter(row["kind"] for row in candidates)
    classification = "、".join(f"{k}={v}" for k, v in sorted(kinds.items())) or "无"
    quoted = shlex.quote(str(obs_path))
    return [
        f"- Run {obs_path.parent.name}；候选 {counts.get('active', 0)}（{classification}）；"
        f"裁决过滤 {counts.get('filtered_by_verdict', 0)}；活跃 worktree {inc.get('active_worktree_count', 0)}；"
        f"增量会话 {counts.get('session_deltas', 0)}。",
        f"- 观测包：{quoted}" + ("（干跑未写入）" if dry_run else ""),
        f"- {PROJECT_ENTRY} obs --file {quoted} --section candidates：TSV，按 next_offset 续页；另可读 sessions / map。",
        f"- {PROJECT_ENTRY} candidate-diff --file {quoted} --id ID",
        f"- {PROJECT_ENTRY} workbench --file {quoted} index：先看已结项；逐项按候选 ID record 引用、判定和待办，不替代完成命令。",
        f"- 执行与结论契约：{SCHEDULED_CONTRACT}。只处理已授权范围；回读作证据，避让活跃工作。",
    ]


def write_observation_pack(day: str, project: str, payload: dict[str, Any], *, keep_days: int = 14, run_key: str | None = None) -> Path:
    """Persist full 0-LLM observation JSON to disk and prune old run directories."""
    out_path = observation_path(day, project, run_key=run_key)
    if not run_key or not out_path.exists():
        atomic_write_json(out_path, payload, mode=0o600)
    if keep_days > 0 and _inc.RUNS_ROOT.is_dir():
        cutoff = (now_sh().date() - timedelta(days=keep_days)).isoformat()
        for child in _inc.RUNS_ROOT.iterdir():
            if child.is_dir() and len(child.name) == 10 and child.name < cutoff:
                shutil.rmtree(child, ignore_errors=True)
    return out_path


# ---------------------------------------------------------------------------
# 6. Stage 2 isolated refactor unit ledger & conflict guard
# ---------------------------------------------------------------------------

def stage2_units_path(day: str, project: str) -> Path:
    return _inc.RUNS_ROOT / day / project / "stage2-units.json"


def load_stage2_units(day: str, project: str) -> dict[str, Any]:
    path = stage2_units_path(day, project)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("units"), dict):
                return data
        except Exception:
            pass
    return {"day": day, "project": project, "units": {}}


def _norm_rel_files(files: list[str], repo_root: Path | None) -> list[str]:
    out: list[str] = []
    for raw in files:
        s = str(raw).strip()
        if not s:
            continue
        p = Path(s)
        if repo_root and p.is_absolute():
            try:
                s = str(p.resolve().relative_to(repo_root.resolve()))
            except ValueError:
                s = str(p)
        out.append(s.lstrip("./"))
    return sorted(dict.fromkeys(out))


def reserve_stage2_unit(
    *,
    day: str,
    project: str,
    unit_id: str,
    title: str,
    files: list[str],
    verify_cmd: str,
    spec_file: str,
    model: str,
    repo_root: Path | None = None,
    request: dict | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically check disjoint file ownership across tonight's Stage 2 units and reserve slot."""
    norm_files = _norm_rel_files(files, repo_root)
    if not norm_files:
        return False, {"ok": False, "error": "empty_files"}
    path = stage2_units_path(day, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ledger = load_stage2_units(day, project)
        units = ledger["units"]
        if unit_id in units and units[unit_id].get("status") in ("dispatched", "done"):
            return True, {"ok": True, "existing": True, "unit": units[unit_id]}
        if unit_id in units and units[unit_id].get("status") == "reserved" and units[unit_id].get("request"):
            unit = units[unit_id]
            if unit["request"] != request:
                return False, {"ok": False, "error": "reserved_payload_changed"}
            return True, {"ok": True, "existing": False, "unit": unit}
        conflicts: list[dict[str, Any]] = []
        wanted = set(norm_files)
        for other_id, other in units.items():
            if other_id == unit_id or other.get("status") == "aborted":
                continue
            overlap = sorted(wanted & set(other.get("files") or []))
            if overlap:
                conflicts.append({"unit_id": other_id, "status": other.get("status"), "overlap_files": overlap})
        if conflicts:
            return False, {"ok": False, "error": "file_overlap", "conflicts": conflicts}
        unit = {
            "unit_id": unit_id,
            "title": title,
            "files": norm_files,
            "verify_cmd": verify_cmd,
            "spec_file": spec_file,
            "model": model,
            "status": "reserved",
            "reserved_at": now_sh().isoformat(timespec="seconds"),
        }
        if request is not None:
            unit["request"] = request
        units[unit_id] = unit
        atomic_write_json(path, ledger)
    return True, {"ok": True, "existing": False, "unit": unit}


def update_stage2_unit(day: str, project: str, unit_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    path = stage2_units_path(day, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ledger = load_stage2_units(day, project)
        unit = ledger["units"].setdefault(unit_id, {"unit_id": unit_id})
        if unit.get("status") in ("done", "aborted") and updates.get("status") in ("reserved", "dispatched"):
            updates = {k: v for k, v in updates.items() if k != "status" and v is not None}
        unit.update(updates)
        atomic_write_json(path, ledger)
    return unit


def build_stage2_refactor_prompt(
    *,
    day: str,
    project: str,
    short_label: str,
    unit_id: str,
    title: str,
    files: list[str],
    spec_text: str,
    verify_cmd: str,
    delivery_hint: str,
    model: str,
    authority_source: str,
) -> str:
    clipped_spec = spec_text.strip()
    if len(clipped_spec.encode("utf-8")) > 8192:
        clipped_spec = clipped_spec[:6000] + "\n...（超长已截断，请按需点读原 spec 文件）"
    files_md = "\n".join(f"- `{f}`" for f in files)
    return render_prompt(
        "stage2_refactor_body",
        short_label=short_label,
        unit_id=unit_id,
        day=day,
        authority_source=authority_source,
        model=model,
        title=title,
        files_md=files_md,
        clipped_spec=clipped_spec,
        verify_cmd=verify_cmd,
        delivery_hint=delivery_hint,
        project_entry=PROJECT_ENTRY,
        project=project,
    )


# ---------------------------------------------------------------------------
# 7. Incremental efficiency ledger (metrics.jsonl)
# ---------------------------------------------------------------------------

BRAIN_ROOT = Path(setting("harness_trace_dir"))
ATCR_SCRIPT = Path(setting("usage_report_command"))


def load_day_agy_usage_by_cid(day: str) -> dict[str, dict[str, int]]:
    """Load per-conversation AGY token stats for ``day`` from auto-task-credit-report (best effort)."""
    if not ATCR_SCRIPT.is_file():
        return {}
    try:
        from importlib.machinery import SourceFileLoader

        loader = SourceFileLoader("atcr_inc_mod", str(ATCR_SCRIPT))
        spec = importlib.util.spec_from_loader("atcr_inc_mod", loader)
        if spec is None or spec.loader is None:
            return {}
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        live = mod.collect_live_day(day)
        by_cid: dict[str, dict[str, int]] = {}
        for c in live.get("agy_calls") or []:
            cid = str(c.get("cid") or "")
            if not cid:
                continue
            inp = int(c.get("input") or (int(c.get("fresh", 0) or 0) + int(c.get("cached", 0) or 0)))
            tot = int(c.get("total") or (inp + int(c.get("output", 0) or 0)))
            acc = by_cid.setdefault(cid, {
                "calls": 0, "first_ctx_tokens": 0, "peak_ctx_tokens": 0, "total_tokens": 0,
                "fresh_input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
            })
            if acc["calls"] == 0:
                acc["first_ctx_tokens"] = inp
            acc["calls"] += 1
            if inp > acc["peak_ctx_tokens"]:
                acc["peak_ctx_tokens"] = inp
            acc["total_tokens"] += tot
            acc["fresh_input_tokens"] += int(c.get("fresh") or 0)
            acc["cache_read_tokens"] += int(c.get("cached") or 0)
            acc["output_tokens"] += int(c.get("output") or 0)
        return by_cid
    except Exception:
        return {}


def _session_trace_stats(
    session_id: str | None,
    *,
    agy_usage_by_cid: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Read-only extraction of file-read count, polling calls, and AGY token usage for one Dreaming session."""
    out: dict[str, Any] = {
        "turn_state": None,
        "duration_min": None,
        "native_session_id": None,
        "unique_files_read": None,
        "total_file_reads": None,
        "planner_calls": None,
        "poll_calls": None,
        "first_ctx_tokens": None,
        "peak_ctx_tokens": None,
        "total_tokens": None,
        "fresh_input_tokens": None,
        "cache_read_tokens": None,
        "output_tokens": None,
    }
    if not session_id or not _inc.CORE_DB.is_file():
        return out
    con = sqlite3.connect(f"file:{_inc.CORE_DB}?mode=ro", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT state, started, finished, native_session_id FROM turns WHERE session_id=? ORDER BY started DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if row:
            out["turn_state"] = row["state"]
            out["native_session_id"] = row["native_session_id"]
            if row["started"] and row["finished"] and row["finished"] >= row["started"]:
                out["duration_min"] = round((row["finished"] - row["started"]) / 60.0, 2)
    except sqlite3.Error:
        return out
    finally:
        con.close()

    cid = out["native_session_id"]
    if cid and agy_usage_by_cid and cid in agy_usage_by_cid:
        u = agy_usage_by_cid[cid]
        out["first_ctx_tokens"] = u["first_ctx_tokens"]
        out["peak_ctx_tokens"] = u["peak_ctx_tokens"]
        out["total_tokens"] = u["total_tokens"]
        for key in ("fresh_input_tokens", "cache_read_tokens", "output_tokens"):
            out[key] = u.get(key)

    tpath: Path | None = None
    if cid:
        cand = BRAIN_ROOT / str(cid) / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            tpath = cand
    if tpath is None and _inc.TRACE_DB.is_file():
        tcon = sqlite3.connect(f"file:{_inc.TRACE_DB}?mode=ro", uri=True, timeout=3.0)
        tcon.row_factory = sqlite3.Row
        try:
            trow = tcon.execute(
                "SELECT path, engine FROM indexed_files WHERE session_id=? ORDER BY last_mtime_ns DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if trow and trow["path"] and trow["engine"] == "agy":
                tpath = Path(trow["path"])
        except sqlite3.Error:
            tpath = None
        finally:
            tcon.close()

    if not tpath or not tpath.is_file():
        return out
    files_seen: set[str] = set()
    read_calls = 0
    planner_calls = 0
    poll_calls = 0
    try:
        with tpath.open("rb") as fp:
            for raw in fp:
                if not raw.endswith(b"\n"):
                    break
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("type") == "PLANNER_RESPONSE":
                    planner_calls += 1
                    for tc in d.get("tool_calls") or []:
                        tname = tc.get("name")
                        if tname in ("read_file", "view_file"):
                            args = tc.get("args") or tc.get("arguments") or {}
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except ValueError:
                                    args = {}
                            if isinstance(args, dict):
                                pval = args.get("Path") or args.get("path") or args.get("AbsolutePath")
                                if pval:
                                    read_calls += 1
                                    files_seen.add(str(pval))
                        elif tname in ("manage_task", "schedule"):
                            poll_calls += 1
    except OSError:
        return out
    out["unique_files_read"] = len(files_seen)
    out["total_file_reads"] = read_calls
    out["planner_calls"] = planner_calls
    out["poll_calls"] = poll_calls
    return out


def record_run_metrics(
    *,
    day: str,
    project: str,
    stage: str,
    session_id: str | None,
    mode: str | None = None,
    obs_inline_bytes: int | None = None,
    obs_full_bytes: int | None = None,
    delta_candidates_active: int | None = None,
    filtered_by_verdict: int | None = None,
    stage2_units_dispatched: int = 0,
    effective_change: bool | None = None,
    agy_usage_by_cid: dict[str, dict[str, int]] | None = None,
    metrics_path: Path | None = None,
    obs_path: str | None = None,
) -> dict[str, Any]:
    """Upsert one incremental efficiency row for (day, project, stage, session_id)."""
    stats = _session_trace_stats(session_id, agy_usage_by_cid=agy_usage_by_cid)
    row = {
        "recorded_at": now_sh().isoformat(timespec="seconds"),
        "day": day,
        "project": project,
        "stage": stage,
        "mode": mode or "delta",
        "session_id": session_id,
        "obs_inline_bytes": obs_inline_bytes,
        "obs_full_bytes": obs_full_bytes,
        "delta_candidates_active": delta_candidates_active,
        "filtered_by_verdict": filtered_by_verdict,
        "stage2_units_dispatched": stage2_units_dispatched,
        "effective_change": effective_change,
        **stats,
    }
    if obs_path:
        try:
            p = Path(obs_path)
            obs = json.loads(p.read_text(encoding="utf-8"))
            if "owner_deltas" in obs:
                ids = {i for session in obs["owner_deltas"]["sessions"] for i in session["owner_input_ids"]}
            else:
                ids = {c["id"] for c in (obs.get("incremental") or {}).get("candidates", [])}
            row["indexed_evidence"] = len(ids)
            ledger = p.with_name("workbench.json")
            row["decisions_recorded"] = (sum(key in ids and entry.get("status") == "done"
                                             for key, entry in json.loads(ledger.read_text()).items())
                                         if ledger.is_file() else None)
        except (OSError, ValueError, KeyError):
            pass
    mp = metrics_path or _inc.METRICS_FILE
    mp.parent.mkdir(parents=True, exist_ok=True)
    dedup_key = (day, project, stage, session_id or "")
    with mp.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        existing_rows: list[dict[str, Any]] = []
        if mp.is_file():
            for ln in mp.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                try:
                    existing_rows.append(json.loads(ln))
                except ValueError:
                    continue
        replaced = False
        for i, er in enumerate(existing_rows):
            if (er.get("day"), er.get("project"), er.get("stage"), er.get("session_id") or "") == dedup_key:
                existing_rows[i] = row
                replaced = True
                break
        if not replaced:
            existing_rows.append(row)
        # Keep recent 500 records (~2 months across 8 lanes)
        existing_rows = existing_rows[-500:]
        tmp = mp.with_suffix(".tmp")
        tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in existing_rows) + "\n", encoding="utf-8")
        os.replace(tmp, mp)
    return row


def load_recent_metrics(*, days: int = 7, metrics_path: Path | None = None) -> list[dict[str, Any]]:
    if obs_path:
        try:
            p = Path(obs_path)
            obs = json.loads(p.read_text(encoding="utf-8"))
            if "owner_deltas" in obs:
                ids = {i for session in obs["owner_deltas"]["sessions"] for i in session["owner_input_ids"]}
            else:
                ids = {c["id"] for c in (obs.get("incremental") or {}).get("candidates", [])}
            row["indexed_evidence"] = len(ids)
            ledger = p.with_name("workbench.json")
            row["decisions_recorded"] = (sum(key in ids and entry.get("status") == "done"
                                             for key, entry in json.loads(ledger.read_text()).items())
                                         if ledger.is_file() else None)
        except (OSError, ValueError, KeyError):
            pass
    mp = metrics_path or _inc.METRICS_FILE
    if not mp.is_file():
        return []
    cutoff = (now_sh().date() - timedelta(days=max(1, days))).isoformat()
    out: list[dict[str, Any]] = []
    for ln in mp.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if isinstance(rec, dict) and str(rec.get("day") or "") >= cutoff:
                out.append(rec)
        except ValueError:
            continue
    return out
