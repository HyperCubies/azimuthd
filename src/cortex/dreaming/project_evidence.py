"""Projection over frozen project observation packs and Git objects."""
import json
from pathlib import Path
import subprocess

from .workbench import tsv_page


def git(repo, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35, check=True,
    ).stdout


def candidate_index(candidates, *, offset, budget):
    return tsv_page([(c["id"], c["kind"], c.get("repo"), c["target"], c["signal"], c["fingerprint"])
                     for c in candidates],
                    ("id", "kind", "repo", "target", "signal", "fingerprint"),
                    offset=offset, budget=budget, point_read="candidate-diff --id ID")


def candidate_diff(obs, candidate_id):
    cand = next((c for c in (obs.get("incremental") or {}).get("candidates", [])
                 if c["id"] == candidate_id), None)
    if not cand:
        raise ValueError("Candidate ID not in this run")
    data = json.dumps(cand, ensure_ascii=False, indent=2)
    detail = cand.get("detail") or {}
    root = cand.get("repo") or obs.get("inspect_root") or obs.get("git_repo")
    base = cand.get("base_rev") or obs.get("last_dreamed_head")
    head = cand.get("head_rev") or obs.get("current_head") or obs.get("observation_head")
    targets = [detail[k] for k in ("lhs_file", "rhs_file") if detail.get(k)] or [cand.get("target")]
    if not root or not head:
        return data + "\n# no anchored Git checkout/revision in this observation"
    try:
        repo = Path(git(root, "rev-parse", "--show-toplevel").strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        return data + "\n# repository unavailable"
    anchor_dir = Path(obs.get("inspect_root") or repo) if not cand.get("repo") else repo
    paths = []
    for target in targets:
        if not target or target == "-":
            continue
        p = Path(target)
        if ".." in p.parts:
            continue
        try:
            paths.append(str((anchor_dir / p).relative_to(repo)))
        except ValueError:
            continue
    if not paths or any(p == "." for p in paths):
        return data + "\n# no Git file paths for this candidate"
    try:
        head = git(repo, "rev-parse", "--verify", "--end-of-options", head + "^{commit}").strip()
        if base:
            base = git(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
            patch = git(repo, "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff",
                        "--no-textconv", base, head, "--", *paths)
        else:
            patch = ""
        return (data + f"\n# Git {base or '(no prior revision)'}..{head}; committed only, not live worktree\n" +
                (patch or "(no committed diff for these paths)"))
    except (OSError, subprocess.SubprocessError):
        return data + "\n# historical Git revision unavailable"
