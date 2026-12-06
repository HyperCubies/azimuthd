"""Read the deployed project activity markers without changing Git or the filesystem."""
from datetime import datetime
from pathlib import Path
import subprocess
import time
from typing import Any


def git_head_and_delta(
    repo: Path,
    since_sha: str | None,
    *,
    subdir: str | None = None,
) -> tuple[str | None, int, list[str]]:
    if not (repo / ".git").exists():
        return None, 0, []
    cp = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    if cp.returncode != 0:
        return None, 0, []
    head = cp.stdout.strip()
    pathspec = ["--", subdir] if subdir else []
    recent_cp = subprocess.run(
        ["git", "-C", str(repo), "log", "-n", "8", "--date=iso-strict", "--pretty=format:%h %ad %s", *pathspec],
        capture_output=True,
        text=True,
        check=False,
    )
    recent_commits = [ln for ln in recent_cp.stdout.splitlines() if ln.strip()]
    if not since_sha:
        return head, (1 if (not subdir or recent_commits) else 0), recent_commits
    if since_sha == head:
        return head, 0, recent_commits
    cnt_cp = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", f"{since_sha}..{head}", *pathspec],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        delta = int(cnt_cp.stdout.strip()) if cnt_cp.returncode == 0 else 1
    except ValueError:
        delta = 1
    return head, delta, recent_commits


def mtime_snapshot(root: Path, timezone, subdirs: tuple[str, ...] = ("docs", "src", "bin", "tools")) -> dict[str, list[dict[str, Any]]]:
    """Surface raw ls -lt modification timestamps without any hardcoded hour cutoff."""
    now_ts = time.time()
    files_meta: list[dict[str, Any]] = []
    for sub in subdirs:
        sp = root / sub
        if not sp.is_dir():
            continue
        for p in sp.rglob("*"):
            if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts or "data-workspace" in p.parts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            files_meta.append({
                "path": str(p.relative_to(root)),
                "bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone).isoformat(timespec="seconds"),
                "age_days": round((now_ts - st.st_mtime) / 86400.0, 2),
            })
    files_meta.sort(key=lambda x: x["age_days"])
    return {
        "most_recently_modified": files_meta[:12],
        "oldest_candidates": list(reversed(files_meta[-12:])) if len(files_meta) > 12 else [],
    }


def active_worktrees(repo: Path) -> list[str]:
    if not (repo / ".git").exists():
        return []
    cp = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=False)
    out: list[str] = []
    for ln in cp.stdout.splitlines():
        if ln.startswith("worktree "):
            wt_p = Path(ln.split(" ", 1)[1].strip())
            if wt_p.resolve() != repo.resolve():
                out.append(str(wt_p))
    return out
