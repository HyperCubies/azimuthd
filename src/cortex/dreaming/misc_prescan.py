"""Read-only, repo-scoped misc observations. Discovering a repo never grants write authority."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import subprocess
import stat

from ..files import atomic_write_json
from .deployment import setting
from . import incremental
from .packaging import build_incremental_package
from .project_evidence import git
from .workbench import read_json


def _repo(path):
    if not path.is_dir():
        path = path.parent
    return Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()


def _resolve_workspace(workspace):
    if not workspace or not Path(workspace).is_absolute():
        return []
    root = Path(workspace).resolve()
    try:
        return [_repo(root)]
    except (OSError, subprocess.SubprocessError):
        # Do not trawl disposable checkouts or guess between sibling projects.
        # Conventional child repo candidates are returned for disambiguation.
        roots = set()
        for folder in (root, root / "data-workspace"):
            if folder.is_dir():
                for p in folder.iterdir():
                    if not p.is_symlink() and (p / ".git").exists():
                        top = _repo(p)
                        if top == p.resolve():
                            roots.add(top)
        return sorted(roots)


def _repo_inputs(repo, *, mode, sessions, marks, active, running, rules, verdicts, base):
    head = git(repo, "rev-parse", "HEAD").strip()
    status = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    index = git(repo, "ls-files", "-v", "-z")
    untracked = set(git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0")) - {""}
    changed = set(git(repo, "diff", "HEAD", "--name-only", "-z").split("\0")) - {""}
    paths = tuple(sorted(changed | untracked))
    # Rolling activity is an actual scanner input, not a proxy for whether HEAD changed.
    recent = git(repo, "log", "--no-merges", "--since=24 hours ago", "--format=%H")
    worktrees = git(repo, "worktree", "list", "--porcelain")
    # Dirty/submodule/sparse/assume-unchanged trees cannot prove reuse.
    uncertain = bool(status or running or not index or any(
        entry and (entry[0].islower() or entry[0] == "S") for entry in index.split("\0")
    )) or any(line.startswith("160000 ") for line in git(repo, "ls-files", "--stage", "-z").split("\0"))
    # Git status does not capture mtime-based scanner inputs or ignored
    # dependencies. Use actual tracked metadata and refuse reuse for sparse /
    # unreadable entries. Rolling Git activity and sweep mode are keyed above.
    stat_keys = []
    index_entries = {entry[2:] for entry in index.split("\0") if entry}
    for rel in sorted(index_entries | set(paths)):
        try:
            info = (repo / rel).lstat()
        except FileNotFoundError:
            uncertain = True
            stat_keys.append((rel, "missing"))
            continue
        uncertain |= stat.S_ISLNK(info.st_mode)
        stat_keys.append((rel, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    ignored = git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    uncertain |= bool(ignored)
    inputs = (head, base, recent, mode, sessions, marks, worktrees, sorted(active), running, rules, verdicts,
              status, index, ignored, paths, stat_keys)
    stamp = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return head, stamp, uncertain, paths


def scan_misc(*, project, mode, day, sessions, marks, previous, running_turns, persist):
    mods = incremental._load_audit_module()
    audit = Path(setting("repo_maint_audit"))
    rules = [incremental._sha256_file(p) for p in (audit, Path(__file__), Path(incremental.__file__),
                                                 Path(__file__).with_name("packaging.py"))]
    verdicts = incremental.load_verdicts(project)
    by_repo = defaultdict(lambda: {"sessions": [], "marks": [], "workspaces": set()})
    unresolved = []
    workspace_groups = defaultdict(list)
    for row in sessions:
        workspace_groups[row.get("workspace") or ""].append(row)
    for workspace, grouped in sorted(workspace_groups.items()):
        try:
            choices = _resolve_workspace(workspace)
        except (OSError, subprocess.SubprocessError):
            choices = []
        if len(choices) == 1:
            entry = by_repo[choices[0]]
            entry["workspaces"].add(workspace)
            entry["sessions"].extend(grouped)
        else:
            unresolved.append({"status": "unresolved_workspace", "workspace": workspace,
                               "possible_repos": list(map(str, choices)),
                               "session_ids": [r["session_id"] for r in grouped]})
    for mark in marks:
        p = Path(str(mark.get("path") or ""))
        try:
            if p.is_absolute():
                by_repo[_repo(p)]["marks"].append(mark)
                continue
        except (OSError, subprocess.SubprocessError):
            pass
        unresolved.append({"status": "unresolved_mark", "workspace": str(p), "mark_id": mark.get("id")})
    for repo, prior in previous.items():
        p = Path(repo)
        # Previously resolved repos remain in the weekly population.
        if p.is_absolute():
            by_repo[p]["workspaces"].update(prior.get("workspaces") or [])
    candidates = []
    results = []
    completed = {}
    cache_dir = incremental.INCREMENTAL_ROOT / project / "prescan"
    for repo, ctx in sorted(by_repo.items()):
        label = hashlib.sha256(str(repo).encode()).hexdigest()[:16]
        cache = cache_dir / (label + ".json")
        workspaces = sorted(ctx["workspaces"])
        base = (previous.get(str(repo)) or {}).get("head")
        def probe():
            worktree_listing = git(repo, "worktree", "list", "--porcelain")
            active = [ln.removeprefix("worktree ") for ln in worktree_listing.splitlines()
                      if ln.startswith("worktree ") and Path(ln.removeprefix("worktree ")).resolve() != repo]
            running = sorted({sid for ws in (workspaces or [str(repo)]) for sid in running_turns(ws)})
            head, stamp, uncertain, paths = _repo_inputs(
                repo, mode=mode, sessions=ctx["sessions"], marks=ctx["marks"],
                active=active, running=running, rules=rules, verdicts=verdicts, base=base)
            return head, stamp, uncertain, active, running, paths
        try:
            start = probe()
            head, stamp, uncertain, active, running, paths = start
            try:
                saved = read_json(cache)
            except (OSError, ValueError):
                saved = {}
            if not uncertain and saved.get("stamp") == stamp and isinstance(saved.get("candidates"), list):
                rows, state = saved["candidates"], "reused"
            else:
                entropy = mods.analyze_repo_entropy(project, str(repo), since_rev=base, skip_twins=True)
                if not entropy.get("exists"):
                    raise ValueError("repository not scanned")
                nb = entropy.setdefault("diff_neighborhood", {})
                nb.setdefault("changed_files", []).extend({"path": item} for item in paths)
                rows = build_incremental_package(
                    project=project, day=day, mode=mode, inspect_root=repo, since_rev=base,
                    last_dreamed_at=None, raw_pain_and_entropy={"entropy_and_diff_scan": entropy},
                    active_worktrees=active, running_turns=running,
                    session_deltas={"total_count": len(ctx["sessions"])},
                    pending_marks=ctx["marks"], persist_cache=False,
                )["candidates"]
                if probe() != start:
                    raise ValueError("scan inputs changed; rescan next run")
                if persist:
                    atomic_write_json(cache, ({"stamp": stamp, "candidates": rows}
                                              if not uncertain else {"status": "uncertain"}), mode=0o600)
                state = "scanned"
            completed[str(repo)] = {"head": head, "workspaces": workspaces}
            results.append({"id": label, "status": state, "repo": str(repo), "workspaces": workspaces,
                            "candidates": len(rows), "active_worktrees": active, "running_turns": running,
                            "stage2": "requires an existing project-specific authorization"})
            candidates.extend({**c, "repo": str(repo), "base_rev": base, "head_rev": head}
                              for c in rows)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            if persist and cache.exists():
                atomic_write_json(cache, {"status": "failed"}, mode=0o600)
            results.append({"id": label, "status": "scan_uncertain", "repo": str(repo),
                            "workspaces": workspaces, "reason": type(exc).__name__})
    for count, entry in enumerate(unresolved, 1):
        results.append({"id": f"U{count}", **entry})
    return results, candidates, completed
