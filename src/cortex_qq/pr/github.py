from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import tempfile
from hashlib import sha256
from urllib.parse import quote, unquote, urlparse

from cortex_qq.pr.release_materials import build_release_materials, SUPPORTED_PROFILES
from typing import Any, Protocol


class PlatformError(RuntimeError):
    """GitHub or Git could not produce an attributable result."""


class HeadDrift(PlatformError):
    def __init__(self, expected: str, actual: str):
        super().__init__(f"PR head moved from {expected} to {actual}")
        self.expected = expected
        self.actual = actual


class UnknownEffect(PlatformError):
    """A write response was lost; callers must read back before retrying."""


@dataclass(frozen=True)
class PRInfo:
    number: int
    head_sha: str
    head_ref: str
    base_ref: str
    title: str
    url: str
    draft: bool = False
    cross_repository: bool = False
    state: str = "OPEN"
    merged_at: str | None = None


@dataclass(frozen=True)
class MergeReadback:
    merged: bool
    head_sha: str
    merge_sha: str | None


@dataclass(frozen=True)
class BasePreparation:
    up_to_date: bool
    conflicted: bool = False
    detail: str = ""


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    target_sha: str
    url: str


@dataclass(frozen=True)
class ReleaseRange:
    previous_tag: str
    target_sha: str
    commits: tuple[dict[str, str], ...]
    pull_requests: tuple[int, ...]
    unassociated_commits: tuple[dict[str, str], ...] = ()


class CommandRunner(Protocol):
    def __call__(
        self, argv: list[str], *, cwd: Path | None = None, timeout: int = 300
    ) -> subprocess.CompletedProcess[str]:
        ...


def run_command(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 300,
    input_text: str | None = None,
    error_cls: type[Exception] = PlatformError,
    fail_prefix: str | None = None,
    exit_prefix: str | None = None,
    run_fn=None,
) -> subprocess.CompletedProcess[str]:
    runner = subprocess.run if run_fn is None else run_fn
    stdin_kw = {"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text}
    try:
        result = runner(
            argv,
            cwd=cwd,
            **stdin_kw,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        prefix = fail_prefix or f"command failed: {argv[0]}"
        raise error_cls(f"{prefix}: {type(exc).__name__}: {exc}") from exc
    if result.returncode != 0:
        prefix = f"{exit_prefix} exited {result.returncode}" if exit_prefix else f"command exited {result.returncode}: {argv[0]}"
        raise error_cls(f"{prefix}: {result.stderr[-4000:]}")
    return result


def _sha(value: Any, field: str) -> str:
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise PlatformError(f"{field} is not a full Git SHA")
    return text


def _pr(raw: Any) -> PRInfo:
    if not isinstance(raw, dict):
        raise PlatformError("GitHub PR response must be an object")
    try:
        number = int(raw["number"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PlatformError("GitHub PR number is invalid") from exc
    return PRInfo(
        number=number,
        head_sha=_sha(raw.get("headRefOid"), "headRefOid"),
        head_ref=str(raw.get("headRefName") or "").strip(),
        base_ref=str(raw.get("baseRefName") or "").strip(),
        title=str(raw.get("title") or "").strip(),
        url=str(raw.get("url") or "").strip(),
        draft=bool(raw.get("isDraft", False)),
        cross_repository=bool(raw.get("isCrossRepository", False)),
        state=str(raw.get("state") or "OPEN").upper(),
        merged_at=str(raw.get("mergedAt") or "").strip() or None,
    )


class GitHubAdapter:
    """Narrow exact-head Git/GitHub effects; deliberately has no deploy API."""

    _PR_FIELDS = (
        "number,headRefOid,headRefName,baseRefName,isDraft,isCrossRepository,"
        "title,url,state,mergedAt,mergeCommit"
    )

    def __init__(
        self,
        repository: str,
        checkout_root: str | Path,
        *,
        runner: CommandRunner = run_command,
    ):
        self.repository = repository
        self.checkout_root = Path(checkout_root)
        self.runner = runner

    def _gh_json(self, argv: list[str], *, cwd: Path | None = None) -> Any:
        result = self.runner(["gh", *argv], cwd=cwd, timeout=300)
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise PlatformError("GitHub CLI returned invalid JSON") from exc

    def list_open(self, base_branch: str) -> list[PRInfo]:
        raw = self._gh_json(
            [
                "pr",
                "list",
                "--repo",
                self.repository,
                "--base",
                base_branch,
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                self._PR_FIELDS,
            ]
        )
        if not isinstance(raw, list):
            raise PlatformError("GitHub PR list must be an array")
        return sorted((_pr(row) for row in raw), key=lambda item: item.number)

    def get(self, number: int) -> PRInfo:
        return _pr(
            self._gh_json(
                [
                    "pr",
                    "view",
                    str(number),
                    "--repo",
                    self.repository,
                    "--json",
                    self._PR_FIELDS,
                ]
            )
        )

    def _checkout_path(self, number: int) -> Path:
        owner, name = self.repository.split("/", 1)
        return self.checkout_root / f"{owner}--{name}" / f"pr-{number}"

    def checkout(self, pr: PRInfo) -> Path:
        if pr.cross_repository:
            raise PlatformError(
                "cross-repository PR heads are outside the trusted lane"
            )
        path = self._checkout_path(pr.number)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not (path / ".git").is_dir():
            if path.exists() and any(path.iterdir()):
                raise PlatformError(
                    f"checkout path is not an empty Git checkout: {path}"
                )
            self.runner(
                [
                    "gh",
                    "repo",
                    "clone",
                    self.repository,
                    str(path),
                    "--",
                    "--no-checkout",
                ],
                timeout=900,
            )
        self.runner(
            [
                "git",
                "fetch",
                "--force",
                "origin",
                f"refs/heads/{pr.base_ref}:refs/remotes/origin/{pr.base_ref}",
            ],
            cwd=path,
            timeout=900,
        )
        self.runner(
            ["git", "fetch", "--force", "origin", f"refs/pull/{pr.number}/head"],
            cwd=path,
            timeout=900,
        )
        fetched = _sha(
            self.runner(["git", "rev-parse", "FETCH_HEAD"], cwd=path).stdout,
            "FETCH_HEAD",
        )
        if fetched != pr.head_sha:
            raise HeadDrift(pr.head_sha, fetched)
        self.runner(["git", "checkout", "--force", "--detach", fetched], cwd=path)
        self.runner(["git", "clean", "-ffd"], cwd=path)
        return path

    def prepare_base(self, pr: PRInfo, checkout: Path) -> BasePreparation:
        base_ref = f"refs/remotes/origin/{pr.base_ref}"
        base_sha = _sha(
            self.runner(["git", "rev-parse", base_ref], cwd=checkout).stdout,
            "base HEAD",
        )
        merge_base = _sha(
            self.runner(["git", "merge-base", base_ref, "HEAD"], cwd=checkout).stdout,
            "merge base",
        )
        if merge_base == base_sha:
            return BasePreparation(True)
        try:
            self.runner(
                ["git", "merge", "--no-commit", "--no-ff", base_ref],
                cwd=checkout,
                timeout=900,
            )
        except PlatformError as exc:
            conflicts = self.runner(
                ["git", "diff", "--name-only", "--diff-filter=U"], cwd=checkout
            ).stdout.strip()
            if conflicts:
                return BasePreparation(
                    False,
                    True,
                    "conflicting paths:\n" + conflicts,
                )
            raise exc
        return BasePreparation(False, False, "latest base merged cleanly")

    def commit_and_push_repair(
        self, pr: PRInfo, checkout: Path, *, message: str
    ) -> str:
        current = _sha(
            self.runner(["git", "rev-parse", "HEAD"], cwd=checkout).stdout,
            "HEAD",
        )
        if current != pr.head_sha:
            raise HeadDrift(pr.head_sha, current)
        self.runner(["git", "add", "--all"], cwd=checkout)
        staged = self.runner(
            ["git", "diff", "--cached", "--name-only"], cwd=checkout
        ).stdout.strip()
        if not staged:
            raise PlatformError("repair produced no repository change")
        self.runner(["git", "config", "user.name", "Reviewer PR Controller"], cwd=checkout)
        self.runner(
            ["git", "config", "user.email", "reviewer-pr-controller@local.invalid"],
            cwd=checkout,
        )
        self.runner(["git", "commit", "-m", message], cwd=checkout, timeout=900)
        new_head = _sha(
            self.runner(["git", "rev-parse", "HEAD"], cwd=checkout).stdout,
            "repair HEAD",
        )
        try:
            self.runner(
                [
                    "git",
                    "push",
                    f"--force-with-lease=refs/heads/{pr.head_ref}:{pr.head_sha}",
                    "origin",
                    f"HEAD:refs/heads/{pr.head_ref}",
                ],
                cwd=checkout,
                timeout=900,
            )
        except PlatformError as exc:
            actual = self.get(pr.number).head_sha
            if actual == new_head:
                return new_head
            if actual != pr.head_sha:
                raise HeadDrift(pr.head_sha, actual) from exc
            raise UnknownEffect(str(exc)) from exc
        actual = self.get(pr.number).head_sha
        if actual != new_head:
            raise HeadDrift(new_head, actual)
        return new_head

    def set_status(self, head_sha: str, *, state: str, description: str) -> None:
        if state not in {"pending", "success", "failure", "error"}:
            raise ValueError("unsupported GitHub commit status")
        self.runner(
            [
                "gh",
                "api",
                "--method",
                "POST",
                f"repos/{self.repository}/statuses/{_sha(head_sha, 'status head')}",
                "-f",
                f"state={state}",
                "-f",
                "context=reviewer/pr-controller",
                "-f",
                f"description={description[:140]}",
            ],
            timeout=300,
        )

    def read_status(self, head_sha: str) -> str | None:
        raw = self._gh_json(
            [
                "api",
                f"repos/{self.repository}/commits/{_sha(head_sha, 'status head')}/status",
            ]
        )
        statuses = raw.get("statuses") if isinstance(raw, dict) else None
        if not isinstance(statuses, list):
            raise PlatformError("GitHub status response is invalid")
        for row in statuses:
            if isinstance(row, dict) and row.get("context") == "reviewer/pr-controller":
                state = str(row.get("state") or "")
                return (
                    state
                    if state in {"pending", "success", "failure", "error"}
                    else None
                )
        return None

    def merge(self, pr: PRInfo) -> MergeReadback:
        current = self.get(pr.number)
        if current.head_sha != pr.head_sha:
            raise HeadDrift(pr.head_sha, current.head_sha)
        try:
            self.runner(
                [
                    "gh",
                    "pr",
                    "merge",
                    str(pr.number),
                    "--repo",
                    self.repository,
                    "--merge",
                    "--match-head-commit",
                    pr.head_sha,
                ],
                timeout=900,
            )
        except PlatformError as exc:
            readback = self.read_merge(pr.number)
            if readback.merged and readback.head_sha == pr.head_sha:
                return readback
            if readback.head_sha != pr.head_sha:
                raise HeadDrift(pr.head_sha, readback.head_sha) from exc
            raise UnknownEffect(str(exc)) from exc
        readback = self.read_merge(pr.number)
        if not readback.merged or readback.head_sha != pr.head_sha:
            raise UnknownEffect(
                "merge command succeeded without matching merged readback"
            )
        return readback

    def read_merge(self, number: int) -> MergeReadback:
        raw = self._gh_json(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                self.repository,
                "--json",
                self._PR_FIELDS,
            ]
        )
        pr = _pr(raw)
        merge_commit = raw.get("mergeCommit") if isinstance(raw, dict) else None
        merge_sha = (
            _sha(merge_commit.get("oid"), "mergeCommit.oid")
            if isinstance(merge_commit, dict) and merge_commit.get("oid")
            else None
        )
        return MergeReadback(
            merged=pr.state == "MERGED" and pr.merged_at is not None,
            head_sha=pr.head_sha,
            merge_sha=merge_sha,
        )

    def branch_head(self, branch: str) -> str:
        raw = self._gh_json(["api", f"repos/{self.repository}/commits/{branch}"])
        if not isinstance(raw, dict):
            raise PlatformError("GitHub branch response is invalid")
        return _sha(raw.get("sha"), "branch head")

    def latest_release(self) -> ReleaseInfo:
        raw = self._gh_json(["api", f"repos/{self.repository}/releases/latest"])
        if not isinstance(raw, dict):
            raise PlatformError("GitHub release response is invalid")
        tag = str(raw.get("tag_name") or "").strip()
        target = str(raw.get("target_commitish") or "").strip()
        if not tag or not target:
            raise PlatformError("GitHub latest release lacks tag or target")
        target_sha = self.branch_head(quote(tag, safe=""))
        return ReleaseInfo(tag, target_sha, str(raw.get("html_url") or ""))

    def release_range(self, previous_tag: str, target_sha: str) -> ReleaseRange:
        target = _sha(target_sha, "release target")
        rows: list[Any] = []
        total: int | None = None
        page = 1
        while total is None or len(rows) < total:
            raw = self._gh_json([
                "api", f"repos/{self.repository}/compare/{previous_tag}...{target}",
                "--method", "GET", "-f", "per_page=100", "-f", f"page={page}",
            ])
            page_rows = raw.get("commits") if isinstance(raw, dict) else None
            page_total = raw.get("total_commits") if isinstance(raw, dict) else None
            if not isinstance(page_rows, list) or not isinstance(page_total, int):
                raise PlatformError("release range response is invalid")
            if total is None:
                total = page_total
            elif page_total != total:
                raise PlatformError("release range changed during pagination")
            rows.extend(page_rows)
            if not page_rows:
                break
            page += 1
        if not rows or total is None or len(rows) != total:
            raise PlatformError("release range must contain every compared commit")
        commits: list[dict[str, str]] = []
        unassociated: list[dict[str, str]] = []
        prs: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise PlatformError("release range commit is invalid")
            sha = _sha(row.get("sha"), "release commit")
            commit = row.get("commit") if isinstance(row.get("commit"), dict) else {}
            subject = str(commit.get("message") or "").splitlines()[0].strip()
            commits.append({"sha": sha, "subject": subject})
            associated: list[Any] = []
            association_page = 1
            while True:
                association_rows = self._gh_json([
                    "api", f"repos/{self.repository}/commits/{sha}/pulls",
                    "--method", "GET", "-f", "per_page=100", "-f",
                    f"page={association_page}",
                ])
                if not isinstance(association_rows, list):
                    raise PlatformError("associated pull request response is invalid")
                associated.extend(association_rows)
                if len(association_rows) < 100:
                    break
                association_page += 1
            associated_with_merged_pr = False
            for item in associated:
                if not isinstance(item, dict):
                    raise PlatformError("associated pull request is invalid")
                try:
                    number = int(item["number"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise PlatformError("associated pull request number is invalid") from exc
                merge_sha = str(item.get("merge_commit_sha") or "").lower()
                if item.get("merged_at"):
                    associated_with_merged_pr = True
                    if merge_sha == sha:
                        prs.add(number)
            if not associated_with_merged_pr:
                unassociated.append({"sha": sha, "subject": subject})
        if commits[-1]["sha"] != target:
            raise PlatformError("release range does not end at the requested target")
        return ReleaseRange(
            previous_tag, target, tuple(commits), tuple(sorted(prs)),
            tuple(unassociated),
        )

    def read_release(self, tag: str) -> ReleaseInfo | None:
        try:
            raw = self._gh_json(["api", f"repos/{self.repository}/releases/tags/{tag}"])
        except PlatformError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        if not isinstance(raw, dict):
            raise PlatformError("GitHub release response is invalid")
        target_sha = self.branch_head(quote(tag, safe=""))
        self._verify_release_materials(raw, tag=tag, target=target_sha)
        return ReleaseInfo(str(raw.get("tag_name") or ""), target_sha,
                           str(raw.get("html_url") or ""))

    def _verify_release_materials(self, raw: dict, *, tag: str, target: str) -> None:
        if raw.get("tag_name") != tag or raw.get("draft") or raw.get("prerelease"):
            raise PlatformError("Release is not the selected formal release")
        assets = raw.get("assets", [])
        descriptor_asset = next((item for item in assets if item.get("name") == "controller-release.json"), None)
        if not descriptor_asset or not descriptor_asset.get("url"):
            raise PlatformError("Release lacks controller-release.json; not update-consumable")
        descriptor = self._gh_json(["api", descriptor_asset["url"], "-H", "Accept: application/octet-stream"])
        release = descriptor.get("release", {})
        if (release.get("version") != tag or release.get("source", {}).get("target_commit") != target
                or release.get("source", {}).get("repository") != self.repository
                or release.get("source", {}).get("tag") != tag):
            raise PlatformError("Release descriptor source/version differs from selected release")
        profile = descriptor.get("target_profile_contract", {})
        if (profile.get("selector") != "binding.agent" or profile.get("comparison") != "exact-string-membership"
                or profile.get("profile_rewrite_permitted") is not False
                or profile.get("supported_target_profiles") != SUPPORTED_PROFILES):
            raise PlatformError("Release descriptor has incompatible profile contract")
        material = descriptor.get("install_contract", {}).get("material", {})
        if (material.get("source_ref") != target
                or not re.fullmatch(r"[0-9a-f]{64}", str(material.get("sha256", "")))):
            raise PlatformError("Release material identity differs from descriptor source")
        expected_prefix = f"https://github.com/{self.repository}/releases/download/{quote(tag, safe='')}/"
        url = material.get("url", "")
        if material.get("kind") != "wheel" or not url.startswith(expected_prefix):
            raise PlatformError("Release descriptor lacks matching wheel material")
        name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        wheel = next((item for item in assets if item.get("name") == name), None)
        if not wheel or not wheel.get("size", 0) or wheel.get("state") != "uploaded":
            raise PlatformError("Release lacks uploaded install material; not update-consumable")
        digest = wheel.get("digest")
        if not digest:
            with tempfile.TemporaryDirectory(prefix="release-readback-") as temporary:
                self.runner(["gh", "release", "download", tag, "--repo", self.repository,
                             "--pattern", name, "--dir", temporary], timeout=900)
                digest = "sha256:" + sha256((Path(temporary) / name).read_bytes()).hexdigest()
        if digest != "sha256:" + material["sha256"]:
            raise PlatformError("Release wheel bytes differ from descriptor material identity")

    def prepare_release_materials(self, *, tag: str, target_sha: str) -> tuple[Path, Path]:
        target = _sha(target_sha, "release target")
        directory = self.checkout_root / self.repository.replace("/", "--") / "releases" / target
        source = directory / "source"
        directory.mkdir(parents=True, exist_ok=True)
        if not (source / ".git").exists():
            self.runner(["gh", "repo", "clone", self.repository, str(source), "--", "--no-checkout"], timeout=900)
        self.runner(["git", "-c", "credential.helper=!gh auth git-credential", "fetch", "origin", target], cwd=source, timeout=900)
        return build_release_materials(source, directory / "assets", repository=self.repository,
                                       tag=tag, target=target)

    def create_release(self, *, tag: str, target_sha: str, notes: str) -> ReleaseInfo:
        target = _sha(target_sha, "release target")
        descriptor, wheel = self.prepare_release_materials(tag=tag, target_sha=target)
        try:
            self.runner([
                "gh", "release", "create", tag, str(descriptor), str(wheel),
                "--repo", self.repository, "--target", target, "--title", tag, "--notes", notes,
            ], timeout=900)
        except PlatformError as exc:
            actual = self.read_release(tag)
            if actual is not None and actual.target_sha == target:
                return actual
            if actual is not None:
                raise UnknownEffect("release tag exists at a different target") from exc
            raise UnknownEffect(str(exc)) from exc
        actual = self.read_release(tag)
        if actual is None or actual.target_sha != target:
            raise UnknownEffect("release command lacked matching readback")
        return actual
