from __future__ import annotations

from ..files import atomic_write_json
from .deployment import load_repo_audit, setting

_atomic_write_json = atomic_write_json  # compat alias during live wrapper cutover

import ast
from collections import Counter
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

TZ_SH = ZoneInfo(setting("timezone"))
REPO_MAINT_AUDIT = Path(setting("repo_maint_audit"))
CORE_DB = Path(setting("core_db"))
TRACE_DB = Path(setting("trace_db"))
STORAGE_SWEEP_STATE = Path(setting("storage_sweep_state"))

STATE_BASE = Path(setting("project_state_dir"))
INCREMENTAL_ROOT = STATE_BASE / "incremental"
RUNS_ROOT = STATE_BASE / "runs"
METRICS_FILE = STATE_BASE / "metrics.jsonl"

AST_INDEX_SCHEMA = 1
VERDICT_SCHEMA = 1
VALID_VERDICT_STATUSES = ("accepted_split", "accepted_drift", "accepted_keep", "deferred_active")
VALID_MODES = ("auto", "delta", "weekly_sweep")

def now_sh() -> datetime:
    return datetime.now(TZ_SH)


def _load_audit_module() -> Any:
    return load_repo_audit(REPO_MAINT_AUDIT)


def _sha256_text(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:length]


def _sha256_file(path: Path, length: int = 16) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return "missing"
    return hashlib.sha256(data).hexdigest()[:length]


def determine_dream_mode(now: datetime | None = None, *, mode_override: str | None = None) -> str:
    """Mon–Sat run strict delta mode; Sunday runs weekly_sweep (still verdict-filtered)."""
    if mode_override in ("delta", "weekly_sweep"):
        return mode_override
    ts = now or now_sh()
    return "weekly_sweep" if ts.weekday() == 6 else "delta"


# ---------------------------------------------------------------------------
# 1. Content-hash & worktree self-invalidating verdict ledger (verdicts.json)
# ---------------------------------------------------------------------------

def verdict_path(project: str) -> Path:
    return INCREMENTAL_ROOT / project / "verdicts.json"


def load_verdicts(project: str) -> dict[str, Any]:
    path = verdict_path(project)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                return data
        except Exception:
            pass
    return {"schema_version": VERDICT_SCHEMA, "project": project, "entries": {}}


def add_verdict(
    project: str,
    *,
    key: str,
    status: str,
    fingerprint: str,
    reason: str,
    worktrees: list[str] | None = None,
    baseline_reads: int | None = None,
    day: str | None = None,
) -> dict[str, Any]:
    if status not in VALID_VERDICT_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {VALID_VERDICT_STATUSES}")
    if not key.strip() or not fingerprint.strip():
        raise ValueError("Verdict requires non-empty key and fingerprint")
    clean_wts = sorted({str(w).strip() for w in (worktrees or []) if str(w).strip()})
    if status == "deferred_active" and not clean_wts:
        raise ValueError("deferred_active verdict requires at least one active worktree (pass --worktrees)")
    path = verdict_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ledger = load_verdicts(project)
        now = now_sh()
        entry: dict[str, Any] = {
            "status": status,
            "fingerprint": fingerprint.strip(),
            "reason": reason.strip(),
            "decided_at": now.isoformat(timespec="seconds"),
            "decided_by_day": day or now.date().isoformat(),
        }
        if clean_wts:
            entry["worktrees"] = clean_wts
        if baseline_reads is not None:
            entry["baseline_reads"] = int(baseline_reads)
        ledger["entries"][key.strip()] = entry
        atomic_write_json(path, ledger)
    return {"ok": True, "project": project, "key": key.strip(), "entry": entry, "path": str(path)}


def clear_verdict(project: str, key: str) -> dict[str, Any]:
    path = verdict_path(project)
    if not path.is_file():
        return {"ok": True, "removed": False, "project": project, "key": key}
    with path.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ledger = load_verdicts(project)
        removed = ledger["entries"].pop(key, None) is not None
        if removed:
            atomic_write_json(path, ledger)
    return {"ok": True, "removed": removed, "project": project, "key": key}


def _worktrees_still_present(bound_wts: set[str], active_worktrees: set[str]) -> bool:
    """Match either canonical full path or basename so repo-map short names and full paths agree."""
    active_tokens = set(active_worktrees) | {Path(a).name for a in active_worktrees}
    return all((w in active_tokens or Path(w).name in active_tokens) for w in bound_wts)


def has_unfrozen_deferred_verdicts(project: str, active_worktrees: list[str] | set[str]) -> bool:
    """0-LLM check: True if any deferred_active verdict's bound worktree has disappeared."""
    active_set = {str(w) for w in active_worktrees if str(w)}
    for entry in load_verdicts(project)["entries"].values():
        if entry.get("status") != "deferred_active":
            continue
        bound_wts = {str(w) for w in (entry.get("worktrees") or []) if str(w)}
        if not bound_wts or not _worktrees_still_present(bound_wts, active_set):
            return True
    return False


def prune_unfrozen_deferred_verdicts(project: str, active_worktrees: list[str] | set[str]) -> list[str]:
    """After mark-complete finishes reviewing unfrozen deferred items, drop dead deferred_active entries."""
    path = verdict_path(project)
    if not path.is_file():
        return []
    active_set = {str(w) for w in active_worktrees if str(w)}
    pruned: list[str] = []
    with path.with_suffix(".lock").open("a") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ledger = load_verdicts(project)
        entries = ledger["entries"]
        for key, entry in list(entries.items()):
            if entry.get("status") != "deferred_active":
                continue
            bound_wts = {str(w) for w in (entry.get("worktrees") or []) if str(w)}
            if not bound_wts or not _worktrees_still_present(bound_wts, active_set):
                entries.pop(key, None)
                pruned.append(key)
        if pruned:
            atomic_write_json(path, ledger)
    return sorted(pruned)


def is_verdict_active(
    entry: dict[str, Any] | None,
    *,
    current_fingerprint: str,
    active_worktrees: set[str] | None = None,
    current_reads: int | None = None,
) -> tuple[bool, str]:
    """Return (is_suppressed, reason). Content-hash or worktree change self-invalidates immediately."""
    if not isinstance(entry, dict):
        return False, "none"
    if current_fingerprint.startswith("unresolvable:") or current_fingerprint.endswith((":du_timeout", ":du_unreadable")):
        return False, "unresolvable_fingerprint"
    if entry.get("fingerprint") != current_fingerprint:
        return False, "fingerprint_changed"
    if entry.get("status") == "deferred_active":
        bound_wts = {str(w) for w in (entry.get("worktrees") or []) if str(w)}
        if not bound_wts:
            return False, "missing_bound_worktree"
        if active_worktrees is not None and not _worktrees_still_present(bound_wts, active_worktrees):
            return False, "worktree_cleared"
    if current_reads is not None and entry.get("baseline_reads") is not None:
        base_r = int(entry["baseline_reads"])
        if current_reads >= max(base_r * 2, base_r + 10):
            return False, "pain_worsened"
    return True, str(entry.get("status") or "matched")


# ---------------------------------------------------------------------------
# 2. Incremental AST fingerprint cache (ast-index.json) — thin cache over repo-maint-audit
# ---------------------------------------------------------------------------

def ast_index_path(project: str) -> Path:
    return INCREMENTAL_ROOT / project / "ast-index.json"


def scan_incremental_twins(
    project: str,
    root: Path,
    changed_paths: set[str],
    *,
    mode: str = "delta",
    min_jaccard: float = 0.70,
    min_func_loc: int = 15,
    persist_cache: bool = True,
) -> dict[str, Any]:
    """Maintain per-file (size:mtime_ns) AST cache and delegate twin matching to repo-maint-audit."""
    mod = _load_audit_module()
    idx_path = ast_index_path(project)
    cached_files: dict[str, Any] = {}
    if idx_path.is_file():
        try:
            raw_idx = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(raw_idx, dict) and raw_idx.get("schema_version") == AST_INDEX_SCHEMA:
                cached_files = dict(raw_idx.get("files") or {})
        except Exception:
            cached_files = {}

    _, py_sources = mod.list_python_sources(root)
    new_files: dict[str, Any] = {}
    cache_hits = 0
    cache_misses = 0
    flat_funcs: list[tuple[str, dict[str, Any], set[str]]] = []

    for pf in py_sources:
        rel = str(pf.relative_to(root))
        try:
            st = pf.stat()
        except OSError:
            continue
        file_key = f"{st.st_size}:{st.st_mtime_ns}"
        prev = cached_files.get(rel)
        if isinstance(prev, dict) and prev.get("file_key") == file_key and isinstance(prev.get("funcs"), list):
            funcs = prev["funcs"]
            cache_hits += 1
        else:
            cache_misses += 1
            try:
                src = pf.read_text(encoding="utf-8", errors="replace")
                funcs = mod.extract_file_functions(src, min_func_loc=min_func_loc)
            except Exception:
                funcs = []
        new_files[rel] = {"file_key": file_key, "funcs": funcs}
        for fn in funcs:
            flat_funcs.append((rel, fn, set(fn.get("shingles") or ())))

    if persist_cache:
        atomic_write_json(idx_path, {
            "schema_version": AST_INDEX_SCHEMA,
            "project": project,
            "updated_at": now_sh().isoformat(timespec="seconds"),
            "files": new_files,
        })

    matched = mod.match_twin_pairs(
        flat_funcs,
        changed_paths,
        min_jaccard=min_jaccard,
        delta_only=(mode == "delta"),
    )
    return {
        "mode": mode,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "indexed_files": len(new_files),
        "indexed_functions": len(flat_funcs),
        "diff_neighborhood_twins": matched["diff_neighborhood_twins"],
        "diverged_twin_pairs": matched["diverged_twin_pairs"],
        "exact_clone_pairs": matched["exact_clone_pairs"],
    }


def _deleted_files_since(root: Path, since_rev: str | None) -> set[str]:
    if not since_rev or not (root / ".git").exists():
        return set()
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "diff", "--diff-filter=D", "--name-only", f"{since_rev}..HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=10,
        )
        return {ln.strip() for ln in out.splitlines() if ln.strip()}
    except Exception:
        return set()


def _untracked_bin_changes(root: Path, last_dreamed_at: str | None) -> set[str]:
    """For non-git roots (e.g. a workspace scripts directory), treat scripts modified since last_dreamed_at as delta files."""
    if (root / ".git").exists():
        return set()
    cutoff = time.time() - 86400.0
    if last_dreamed_at:
        try:
            cutoff = datetime.fromisoformat(last_dreamed_at).timestamp()
        except ValueError:
            pass
    changed: set[str] = set()
    bin_dir = root / "bin"
    if bin_dir.is_dir():
        for p in bin_dir.iterdir():
            if p.is_file() and not p.is_symlink():
                try:
                    if p.stat().st_mtime > cutoff:
                        changed.add(str(p.relative_to(root)))
                except OSError:
                    continue
    return changed


# ---------------------------------------------------------------------------
# 3. Preference drift verdict filtering
# ---------------------------------------------------------------------------

def _iter_blocks(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("blocks"), list):
        return [b for b in raw["blocks"] if isinstance(b, dict)]
    if isinstance(raw, list):
        return [b for b in raw if isinstance(b, dict)]
    return []


def filter_preference_drift(
    raw_drift: list[dict[str, Any]],
    hot_snapshot: dict[str, Any] | None,
    *,
    project: str = "preference-dream",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter project_boundary.scan_hot() hits through content-hash verdicts.json."""
    text_by_loc: dict[tuple[str, str | None, str], str] = {}
    if isinstance(hot_snapshot, dict):
        for blk in _iter_blocks(hot_snapshot.get("global")):
            if blk.get("id"):
                text_by_loc[("global", None, str(blk["id"]))] = str(blk.get("text") or "")
        for tag, spec in (hot_snapshot.get("tags") or {}).items():
            for blk in _iter_blocks(spec):
                if blk.get("id"):
                    text_by_loc[("tag", str(tag), str(blk["id"]))] = str(blk.get("text") or "")
        for chan, spec in (hot_snapshot.get("channels") or {}).items():
            for blk in _iter_blocks(spec):
                if blk.get("id"):
                    text_by_loc[("channel", str(chan), str(blk["id"]))] = str(blk.get("text") or "")

    ledger = load_verdicts(project)["entries"]
    active: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for item in raw_drift:
        scope = str(item.get("scope") or "")
        target = item.get("target")
        bid = str(item.get("id") or "")
        reasons = sorted(str(r) for r in (item.get("reasons") or []))
        key = f"pref_drift:{scope}:{target or '-'}:{bid}"
        loc = (scope, target, bid)
        if loc not in text_by_loc:
            fp = f"unresolvable:{scope}:{bid}"
            active.append({**item, "verdict_key": key, "fingerprint": fp, "verdict_note": "block_text_missing"})
            continue
        fp = _sha256_text(f"{text_by_loc[loc]}|{','.join(reasons)}", 16)
        enriched = {**item, "verdict_key": key, "fingerprint": fp}
        ok, why = is_verdict_active(ledger.get(key), current_fingerprint=fp)
        if ok:
            suppressed.append({**enriched, "suppressed_by": why})
        else:
            if key in ledger:
                enriched["verdict_invalidated"] = why
            active.append(enriched)
    return active, suppressed


# ---------------------------------------------------------------------------
# 4. Storage-Infra true-delta blocker detection (replaces unconditional <25%)
# ---------------------------------------------------------------------------

def _dir_bytes_fast(path: Path) -> tuple[int | None, str]:
    """Return (bytes_or_none, status). Accepts GNU du integer output even when rc=1 (partial perm warn)."""
    if not path.exists():
        return None, "missing"
    try:
        if path.is_file():
            return path.stat().st_size, "ok"
        cp = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, timeout=15, check=False)
        first_tok = (cp.stdout.strip().split() or [""])[0]
        if first_tok.isdigit():
            return int(first_tok), ("ok" if cp.returncode == 0 else "partial_rc1")
        return None, "unreadable"
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "unreadable"


def collect_storage_delta(
    proj_state: dict[str, Any] | None = None,
    *,
    sweep_state_path: Path = STORAGE_SWEEP_STATE,
    project: str = "storage-infra",
    emergency_free_ratio: float = 0.10,
    drop_alert_bytes: int = 5 * 1024**3,
) -> dict[str, Any]:
    """Compute true 0-LLM delta triggers for Storage-Infra instead of unconditional <25% daily wakeups."""
    st = proj_state or {}
    ledger = load_verdicts(project)["entries"]
    disks: dict[str, dict[str, Any]] = {}
    prev_avail = st.get("last_disk_avail_bytes") or {}
    disk_alerts: list[dict[str, Any]] = []

    for mp in ("/", setting("storage_mount")):
        try:
            vfs = os.statvfs(mp)
            avail = vfs.f_bavail * vfs.f_frsize
            total = vfs.f_blocks * vfs.f_frsize
            free_ratio = avail / max(1, total)
            disks[mp] = {
                "avail_bytes": avail,
                "total_bytes": total,
                "free_pct": round(free_ratio * 100.0, 2),
            }
            if free_ratio < emergency_free_ratio:
                disk_alerts.append({"mount": mp, "reason": "below_10pct_emergency", "free_pct": round(free_ratio * 100.0, 2)})
            elif mp in prev_avail and (int(prev_avail[mp]) - avail) >= drop_alert_bytes:
                dropped_gb = round((int(prev_avail[mp]) - avail) / (1024**3), 2)
                disk_alerts.append({"mount": mp, "reason": "rapid_drop_ge_5gib", "dropped_gib": dropped_gb, "free_pct": round(free_ratio * 100.0, 2)})
        except OSError:
            continue

    sweep_errors: list[dict[str, Any]] = []
    deferred_steps: list[dict[str, Any]] = []
    active_blockers: list[dict[str, Any]] = []
    suppressed_blockers: list[dict[str, Any]] = []
    sweep_age_min: float | None = None

    if not sweep_state_path.is_file():
        sweep_errors.append({"step": "dream_sweep", "error": "sweep_state_missing"})
    else:
        try:
            sdata = json.loads(sweep_state_path.read_text(encoding="utf-8"))
            fin = float(sdata.get("finished_at") or sdata.get("started_at") or 0.0)
            if fin > 0:
                sweep_age_min = round((time.time() - fin) / 60.0, 1)
                if sweep_age_min > 180.0:
                    sweep_errors.append({"step": "dream_sweep", "error": f"stale_{sweep_age_min}m"})
            steps = sdata.get("steps") or {}
            for sname, sres in steps.items():
                if not isinstance(sres, dict):
                    continue
                if sres.get("status") == "deferred" and not sres.get("error") and not sres.get("stderr"):
                    deferred_steps.append({
                        "step": sname,
                        "reason": str(sres.get("reason") or "deferred")[:200],
                    })
                elif sres.get("ok") is False or sres.get("error"):
                    sweep_errors.append({
                        "step": sname,
                        "error": str(sres.get("error") or sres.get("stderr") or sres.get("reason") or "failed")[:200],
                    })
                for root_item in sres.get("roots") or []:
                    if isinstance(root_item, dict) and root_item.get("errors"):
                        sweep_errors.append({"step": f"{sname}:{root_item.get('root')}", "error": str(root_item["errors"])[:200]})
                for res_item in sres.get("results") or []:
                    if not isinstance(res_item, dict) or not res_item.get("skipped"):
                        continue
                    reason = str(res_item["skipped"])
                    if reason == "recent_mtime" or reason.startswith("protected_by_ledger:"):
                        continue
                    target = str(res_item.get("target") or "")
                    sz, sz_status = _dir_bytes_fast(Path(target)) if target else (None, "missing")
                    key = f"storage_blocker:{target or sname}"
                    if sz is not None:
                        bucket = int(sz // (512 * 1024**2))
                        fp = f"{_sha256_text(reason, 10)}:b{bucket}"
                    else:
                        fp = f"{_sha256_text(reason, 10)}:du_{sz_status}"
                    cand = {
                        "key": key,
                        "fingerprint": fp,
                        "target": target or sname,
                        "reason": reason,
                        "bytes": sz,
                        "size_status": sz_status,
                    }
                    ok, why = is_verdict_active(ledger.get(key), current_fingerprint=fp)
                    if ok:
                        suppressed_blockers.append({**cand, "suppressed_by": why})
                    else:
                        if key in ledger:
                            cand["verdict_invalidated"] = why
                        active_blockers.append(cand)
        except Exception as exc:
            sweep_errors.append({"step": "dream_sweep", "error": f"parse_failed:{exc}"})

    needs_llm = bool(disk_alerts or sweep_errors or active_blockers)
    return {
        "needs_llm": needs_llm,
        "disks": disks,
        "disk_alerts": disk_alerts,
        "sweep_age_min": sweep_age_min,
        "sweep_errors": sweep_errors,
        "deferred_steps": deferred_steps,
        "active_blockers": active_blockers,
        "suppressed_blockers": suppressed_blockers,
    }
