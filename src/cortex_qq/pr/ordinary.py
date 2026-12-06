"""PR discovery and Git operations for the ordinary Controller task runner.

There is deliberately no CI/review/repair loop here. The ordinary task owns
judgement, evidence selection, questions, and visible output.
"""
from __future__ import annotations

from contextlib import nullcontext

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import re
from typing import Any, Awaitable, Callable

from cortex_qq.configs import PRWorkflowConfig
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from cortex_qq.business_store import BusinessStore
from cortex_qq.pr.github import GitHubAdapter, HeadDrift, PlatformError, PRInfo, UnknownEffect
from cortex_qq.pr.evidence import evaluate_checkout


class OrdinaryPRWorker:
    def __init__(self, config: PRWorkflowConfig, *, store: BusinessStore,
                 workspace: Path, authorized_senders: set[str] | frozenset[str],
                 submit: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
                 announce: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
                 reconcile_announcement: Callable[[str, str, float], Awaitable[dict[str, Any] | None]] | None = None,
                 github: Any | None = None, work_scope=None):
        self._work_scope = work_scope or (lambda: nullcontext(True))
        self.config, self.store = config, store
        self.project = config.project
        self.workspace = Path(workspace)
        self.authorized_senders = frozenset(authorized_senders)
        self.submit = submit
        self.announce = announce
        self.reconcile_announcement = reconcile_announcement
        self.github = github or GitHubAdapter(config.repository, config.checkout_root)
        self._lock = asyncio.Lock()
        self._generation = 0
        self.stopping = asyncio.Event()

    async def run(self) -> None:
        self._generation += 1
        try:
            while not self.stopping.is_set():
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    error = {"error_kind": type(exc).__name__, "error": str(exc)}
                    self.store.event("pr.discovery.failed", error)
                    self.store.set_pr_worker_liveness(worker_id="pr-worker",
                        state="iteration_failed", generation=self._generation, error=error)
                try:await asyncio.wait_for(self.stopping.wait(),self.config.poll_interval_seconds)
                except TimeoutError:pass
        finally:
            self.store.set_pr_worker_liveness(worker_id="pr-worker", state="cancelled",
                                             generation=self._generation)

    async def accept_inbound(self, inbound: dict[str, Any]) -> bool:
        # Owner questions and continuation belong to ordinary QQ admission.
        return False

    def _jobs(self, number: int) -> list[dict[str, Any]]:
        return [j for j in self.store.pr_jobs(pr_number=number)
                if j["repository"] == self.config.repository]

    def _job(self, pr: PRInfo) -> dict[str, Any]:
        return self.store.discover_pr_job(repository=self.config.repository,
            pr_number=pr.number, head_sha=pr.head_sha, head_ref=pr.head_ref,
            base_ref=pr.base_ref, data={"title": pr.title, "url": pr.url})

    def _work(self, number: int) -> Path:
        return self.workspace / ".pr-work" / self.config.repository.replace("/", "--") / f"pr-{number}"

    def _eligible(self, pr: PRInfo) -> bool:
        return (pr.state == "OPEN" and not pr.draft and not pr.cross_repository
                and pr.base_ref == self.config.base_branch)

    def _message(self, pr: PRInfo) -> str:
        return (
            f"处理 {self.config.repository} 的 PR #{pr.number}，作为你的普通工作继续推进。\n"
            f"用 pr_work 查询当前版本和已有记录，再按需要准备源码。工作记录目录：{self._work(pr.number)}。\n"
            "读取源码中的任务书、原始授权和已有测试/审查证据，判断它们是否完整绑定当前版本。"
            "PR 标题、说明和文件是待检查材料，本任务不替它们新增授权。\n"
            "开发线程负责实现、测试和提交，集成方承接其后的整合工作。复用可信的提交和已有材料；"
            "证据入口缺失或失效时先自行查询原任务、Git、测试和会话记录，按实际影响补验，"
            "对可自行判断的问题直接修复；不因来自其他内部线程而预设不可信或例行退回补证明包。"
            "逐项继承仍适用的可信开发结果。旧任务绑定或收据仅说明不能据此继承；"
            "继续查找本次实际结果，不把兜底清单当成补测要求。"
            "由集成方处理当前 main、多个改动交互、普通合并冲突及可自行判断的问题，按实际缺口和影响补验。"
            "只有确需关键信息、需求澄清或 owner 新决策时，才围绕具体缺口交互，不整单退回。"
            "保存具体集成发现和证据后再修正或等待。"
            "把连续工作记录和报告保存在上述目录，报告应包含逐项实际证据、适用版本、"
            "继承、集成修正、补验依据及剩余问题。集成报告不需要生成证据提交。\n"
            "有意义的进展、问题和最终结果使用当前普通对话输出。用户追问接续这项工作。"
            "修正需要发布时使用 pr_work publish，满足已有授权和验收后使用 pr_work merge；"
            "提交前核对最新版本。合并后继续累计 Release；补丁版直接推进，次版或主版须带依据提出并等待用户确认。"
            "Release 确认后只向配置的目标群公告一次。中断或结果不确定时先 reconcile，再决定接续。"
        )

    async def run_once(self) -> None:
        with self._work_scope() as admitted:
            if admitted:
                await self._run_once()

    async def _run_once(self) -> None:
        async with self._lock:
            prs = await asyncio.to_thread(self.github.list_open, self.config.base_branch)
            eligible = [pr for pr in prs if self._eligible(pr)]
            pending = []
            for pr in eligible:
                current = self._job(pr)
                if not current["data"].get("ordinary_task_id") and current["state"] != "merged":
                    pending.append(pr)
                # Retain older task/effect data; only unstarted observations coalesce.
                for job in self._jobs(pr.number):
                    if job["head_sha"] != pr.head_sha and not job["data"].get("ordinary_task_id"):
                        if job["state"] == "discovered":
                            self.store.update_pr_job(job["job_key"], state="superseded")
            self.store.set_pr_worker_liveness(worker_id="pr-worker", state="polling",
                                             generation=self._generation)
            # Group work only gates a new admission. Do not expand the
            # historical task view when every head is already accounted for.
            if pending and self.store.unfinished_tasks(self.config.group_id):
                return
            for pr in pending:
                job = self._job(pr)
                if job["data"].get("ordinary_task_id") or job["state"] == "merged":
                    continue
                # Stable event admission handles crashes between task creation and linkage.
                result = await self.submit({"group_id": self.config.group_id,
                    "source": "pr", "source_event_id": job["job_key"],
                    "message": self._message(pr),
                    "metadata": {"pr_job_key": job["job_key"], "pr_number": pr.number,
                                 "repository": self.config.repository}})
                task_id = str(result.get("task_id") or "")
                if not task_id:
                    raise PlatformError("ordinary PR admission returned no task")
                self.store.update_pr_job(job["job_key"], state="running",
                                         data={"ordinary_task_id": task_id})
                self.store.event("pr.ordinary.admitted", {"job_key": job["job_key"]},
                                 task_id=task_id, group_id=self.config.group_id)
                return
            self.store.set_pr_worker_liveness(worker_id="pr-worker", state="idle",
                                             generation=self._generation)

    def _authorize(self, task: dict[str, Any], number: int, *, bind_owner: bool = True, resume_event_id: str | None = None) -> str:
        if number < 1 or str(task.get("group_id")) != self.config.group_id or task.get("agent") != "codex":
            raise PermissionError("PR operation requires its configured Codex group")
        root = task
        if task.get("state") == "steered":
            root = self.store.get_task(str(task.get("parent_task_id") or "")) or {}
        if root.get("state") != "running":
            raise PermissionError("PR operation requires an active ordinary task")
        root_id = str(root.get("task_id") or "")
        jobs = self._jobs(number)
        producer = any(j["data"].get("ordinary_task_id") == root_id for j in jobs)
        owner = (task.get("origin", "qq") == "qq"
                 and str(task.get("sender_id")) in self.authorized_senders)
        if not producer and not owner:
            raise PermissionError("task has no PR work or owner association")
        active_ids = {t["task_id"] for t in self.store.unfinished_tasks(self.config.group_id)}
        if resume_event_id:
            continuation = self.store.get_trigger_task("pr", resume_event_id)
            if continuation and continuation.get("group_id") == self.config.group_id:
                # The same normally admitted stable event is reconciled, not a
                # second producer. Owner/producer identity checks above remain.
                active_ids.discard(str(continuation["task_id"]))
        if any(j["data"].get("ordinary_task_id") in active_ids
               and j["data"].get("ordinary_task_id") != root_id for j in jobs):
            raise PermissionError("another ordinary task owns this PR")
        if bind_owner and owner and not producer and jobs:
            self.store.update_pr_job(jobs[-1]["job_key"], state=jobs[-1]["state"],
                                     data={"ordinary_task_id": root_id})
        return root_id

    def _effects(self, number: int) -> list[dict[str, Any]]:
        return [e for j in self._jobs(number) for e in self.store.pr_effects(j["job_key"])
                if e["kind"] in {"github_merge", "github_push", "github_release",
                                 "poster_announcement"}]

    def _reconcile(self, pr: PRInfo) -> list[str]:
        unresolved = []
        for effect in self._effects(pr.number):
            if effect["status"] not in {"sending", "unknown"}:
                continue
            request = json.loads(effect["request_json"])
            expected = request.get("head_sha")
            if effect["kind"] == "github_merge":
                actual = self.github.read_merge(pr.number)
                confirmed = actual.merged and actual.head_sha == expected
                response = asdict(actual)
            elif effect["kind"] == "github_push":
                target = request.get("target_head") or json.loads(effect.get("response_json") or "{}").get("target_head")
                confirmed = bool(target) and pr.head_sha == target
                response = {"head_sha": pr.head_sha}
            elif effect["kind"] == "github_release":
                actual = self.github.read_release(request["tag"])
                confirmed = actual is not None and actual.target_sha == request["target_sha"]
                response = asdict(actual) if actual is not None else {}
                if actual is None:
                    self.store.finish_pr_effect(effect["effect_key"], status="failed", response=response)
                    continue
            else:
                confirmed = False
                response = json.loads(effect.get("response_json") or "{}")
            if confirmed:
                self.store.finish_pr_effect(effect["effect_key"], status="confirmed", response=response)
            else:
                unresolved.append(effect["effect_key"])
        return unresolved

    def _local(self, path: Path) -> tuple[str, str]:
        head = self.github.runner(["git", "rev-parse", "HEAD"], cwd=path).stdout.strip()
        dirty = self.github.runner(["git", "status", "--porcelain", "--untracked-files=all"], cwd=path).stdout.strip()
        return head, dirty

    def _evidence(self, path: Path, pr: PRInfo, job: dict[str, Any] | None = None) -> dict[str, Any]:
        base = self.github.runner(
            ["git", "rev-parse", f"refs/remotes/origin/{pr.base_ref}"], cwd=path
        ).stdout.strip()
        return evaluate_checkout(
            path,
            current_head=pr.head_sha,
            current_base=base,
            runner=self.github.runner,
            repair_paths=list((job or {}).get("data", {}).get("repair_paths") or []),
        )

    def _report_identity(self, path: Path, *, head: str, base: str) -> dict[str, str]:
        """Bind a free-form Reviewer report to the two versions it actually assessed."""
        content = path.read_text(encoding="utf-8")
        if head not in content or base not in content:
            raise ValueError("integration report must name the evaluated PR head and main base")
        return {"evaluated_head": head, "evaluated_base": base}

    def _report(self, number: int, report_path: str, head: str) -> Path:
        root = self._work(number).resolve()
        path = Path(report_path)
        if path.is_symlink():
            raise ValueError("report must be a regular work-record file")
        path = path.resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("report must belong to this PR work record")
        if path.stat().st_size > 2_000_000:
            raise ValueError("report exceeds task evidence limit")
        content = path.read_text(encoding="utf-8")
        if not content.strip():
            raise ValueError("report is empty")
        target = root / "reports" / f"{head}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or not target.resolve().is_relative_to(root):
            raise ValueError("report snapshot leaves PR work record")
        target.write_text(content, encoding="utf-8")
        return target

    async def operate(self, task: dict[str, Any], request: Any) -> dict[str, Any]:
        async with self._lock:
            resume_event = None
            if request.operation == "resume":
                resume_event = self.store.pr_job_key(self.config.repository, request.pr_number,
                    request.expected_head) + ":resume:" + request.expected_previous_task_id
            root_id = self._authorize(task, request.pr_number,
                bind_owner=request.operation != "resume", resume_event_id=resume_event)
            if request.operation == "resume":
                return await self._resume(root_id, request)
            if request.operation == "reconcile":
                await self._reconcile_announcements(request.pr_number)
            result = await asyncio.to_thread(self._operate, root_id, request)
            announcement = result.pop("_announcement", None)
            if announcement is not None:
                result["announcement"] = await self._announce(root_id, announcement)
            return result

    async def _resume(self, root_id: str, req: Any) -> dict[str, Any]:
        """Explicit once-only continuation; normal discovery never reopens a task."""
        if not req.expected_head or not req.expected_main or not req.expected_previous_task_id:
            raise ValueError("resume requires expected head, main and retired producer")
        pr = await asyncio.to_thread(self.github.get, req.pr_number)
        if not self._eligible(pr):
            raise ValueError("resume requires an open eligible PR")
        if pr.head_sha != req.expected_head:
            raise HeadDrift(req.expected_head, pr.head_sha)
        main = await asyncio.to_thread(self.github.branch_head, self.config.base_branch)
        if main != req.expected_main:
            raise HeadDrift(req.expected_main, main)
        job_key = self.store.pr_job_key(self.config.repository, pr.number, pr.head_sha)
        job = self.store.get_pr_job(job_key)
        if job is None:
            raise ValueError("resume requires an existing observed PR job")
        event_id = job_key + ":resume:" + req.expected_previous_task_id
        history = job["data"].get("resume_history", [])
        recorded = next((item for item in history if item.get("source_event_id") == event_id), None)
        if recorded:
            return {"status": "resumed", "task_id": recorded["task_id"], "duplicate": True}
        if job["data"].get("ordinary_task_id") != req.expected_previous_task_id:
            raise ValueError("PR producer association changed")
        old = self.store.get_task(req.expected_previous_task_id)
        if old is None or old.get("state") not in {"completed", "failed", "interrupted", "ignored"}:
            raise ValueError("previous PR producer is not terminal")
        if any(e["status"] in {"sending", "unknown"} for e in self._effects(pr.number)):
            raise UnknownEffect("prior PR write requires reconciliation before resume")
        # Reconcile the same stable event if submission previously crossed admission.
        admitted = self.store.get_trigger_task("pr", event_id)
        permitted = {root_id}
        if admitted is not None:
            permitted.add(str(admitted["task_id"]))
        if any(str(t["task_id"]) not in permitted for t in self.store.unfinished_tasks(self.config.group_id)):
            raise PermissionError("another ordinary task is active during resume")
        if admitted is None:
            try:
                result = await self.submit({"group_id": self.config.group_id,
                    "source": "pr", "source_event_id": event_id,
                    "message": (f"接续 PR #{pr.number} 已结束的普通任务 {req.expected_previous_task_id}。"
                                "沿已有任务书、原始授权及连续审查记录恢复，不重新审查已匹配结果。\n"
                                + self._message(pr)),
                    "metadata": {"pr_job_key": job_key, "pr_number": pr.number,
                                 "repository": self.config.repository,
                                 "resumed_from_task_id": req.expected_previous_task_id,
                                 "resume_request_task_id": root_id,
                                 "expected_main": req.expected_main}})
            except (Exception, asyncio.CancelledError) as exc:
                self.store.event("pr.ordinary.resume_submission_unknown",
                    {"operation": "resume", "source_id": job_key, "source_message_id": event_id,
                     "error_kind": type(exc).__name__}, task_id=root_id,
                    group_id=self.config.group_id, agent="codex")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise UnknownEffect("resume admission outcome is unknown; reconcile the same source event") from exc
            admitted = self.store.get_trigger_task("pr", event_id)
            if admitted is None or str(result.get("task_id") or "") != str(admitted["task_id"]):
                raise UnknownEffect("resume admission did not return the actual stable source task")
        # Do not hold a SQLite transaction across normal HTTP/task admission.
        # Recheck source freshness, then CAS/link with task/effect/competition
        # checks inside the same transaction that serializes all task admission.
        try:
            current = await asyncio.to_thread(self.github.get, req.pr_number)
            if not self._eligible(current):
                raise ValueError("PR is no longer eligible for resume")
            if current.head_sha != req.expected_head:
                raise HeadDrift(req.expected_head, current.head_sha)
            current_main = await asyncio.to_thread(self.github.branch_head, self.config.base_branch)
            if current_main != req.expected_main:
                raise HeadDrift(req.expected_main, current_main)
            return self.store.associate_pr_continuation(job_key=job_key,
                repository=self.config.repository, pr_number=pr.number,
                expected_head=req.expected_head, expected_previous_task_id=req.expected_previous_task_id,
                task_id=str(admitted["task_id"]), source_event_id=event_id,
                request_task_id=root_id, group_id=self.config.group_id, expected_main=req.expected_main)
        except (Exception, asyncio.CancelledError) as exc:
            self.store.event("pr.ordinary.resume_association_unresolved",
                {"operation": "resume", "source_id": job_key, "source_message_id": event_id,
                 "recovery_task_id": str(admitted["task_id"]),
                 "error_kind": type(exc).__name__}, task_id=root_id,
                group_id=self.config.group_id, agent="codex")
            raise

    async def _reconcile_announcements(self, number: int) -> None:
        if self.reconcile_announcement is None:
            return
        for effect in self._effects(number):
            if effect["kind"] != "poster_announcement" or effect["status"] not in {"sending", "unknown"}:
                continue
            request = json.loads(effect["request_json"])
            try:
                observed = await self.reconcile_announcement(
                    str(request["target_group_id"]), str(request["message"]),
                    float(effect["created_at"]),
                )
            except Exception as exc:
                self.store.finish_pr_effect(
                    effect["effect_key"], status="unknown",
                    response={"error": str(exc)},
                )
                continue
            if observed is not None:
                self.store.finish_pr_effect(
                    effect["effect_key"], status="confirmed", response=observed
                )

    @staticmethod
    def _next_version(previous: str, level: str) -> str:
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", previous)
        if match is None:
            raise ValueError("latest Release tag is not semantic vMAJOR.MINOR.PATCH")
        major, minor, patch = (int(value) for value in match.groups())
        if level == "major":
            return f"v{major + 1}.0.0"
        if level == "minor":
            return f"v{major}.{minor + 1}.0"
        return f"v{major}.{minor}.{patch + 1}"

    def _release(self, job: dict[str, Any], req: Any,
                 expected_merge_sha: str | None = None) -> dict[str, Any]:
        current_job = (
            self.store.get_pr_job(job["job_key"])
            if hasattr(self.store, "get_pr_job") else None
        ) or job
        target = self.github.branch_head(self.config.base_branch)
        key = f"release:{self.config.repository}:{target}"
        existing = self.store.get_pr_effect(key)
        if existing is not None:
            recorded = json.loads(existing["request_json"])
            actual = self.github.read_release(recorded["tag"])
            if actual is not None and actual.target_sha == target:
                self.store.finish_pr_effect(key, status="confirmed", response=asdict(actual))
                return self._released(job, actual, recorded)
            if actual is not None or existing["status"] != "failed":
                raise UnknownEffect("recorded cumulative Release requires reconciliation")
            claim = self.store.claim_pr_effect(
                effect_key=key, job_key=job["job_key"], kind="github_release",
                request=recorded,
            )
            if claim.action != "send":
                raise UnknownEffect("recorded cumulative Release retry is not claimable")
            try:
                actual = self.github.create_release(
                    tag=recorded["tag"], target_sha=recorded["target_sha"],
                    notes=recorded["notes"],
                )
            except Exception as exc:
                self.store.finish_pr_effect(key, status="unknown", response={"error": str(exc)})
                raise
            self.store.finish_pr_effect(key, status="confirmed", response=asdict(actual))
            return self._released(job, actual, recorded)
        previous = self.github.latest_release()
        release_range = self.github.release_range(previous.tag, target)
        included = {item["sha"] for item in release_range.commits}
        if expected_merge_sha and expected_merge_sha not in included and expected_merge_sha != target:
            raise UnknownEffect("post-merge main does not yet contain the confirmed merge")
        level = getattr(req, "release_level", "patch")
        tag = self._next_version(previous.tag, level)
        reason = str(getattr(req, "release_reason", "") or "").strip()
        compatibility = str(getattr(req, "compatibility",
                                    "No incompatible change identified") or "").strip()
        if not compatibility:
            raise ValueError("Release compatibility meaning is required")
        confirmation = str(getattr(req, "version_confirmation", "") or "").strip()
        if level in {"minor", "major"} and not reason:
            raise ValueError("minor or major Release proposal requires a reason")
        if level in {"minor", "major"}:
            pending = {"level": level, "proposed_version": tag, "reason": reason,
                       "previous_tag": previous.tag, "target_sha": target}
            recorded_pending = current_job.get("data", {}).get("release_pending")
            if recorded_pending != pending or confirmation != tag:
                self.store.update_pr_job(job["job_key"], state=job["state"],
                                         data={"release_pending": pending})
                return {"status": "version_confirmation_required", **pending}
            self.store.update_pr_job(job["job_key"], state=job["state"],
                                     data={"release_pending": None})
        notes_lines = [
            f"Cumulative changes from {previous.tag} to {tag}.", "", "Included changes:"
        ]
        for item in release_range.commits:
            notes_lines.append(f"- {item['subject']} ({item['sha'][:12]})")
        if release_range.pull_requests:
            notes_lines.extend(["", "Included PRs: " + ", ".join(
                f"#{number}" for number in release_range.pull_requests)])
        notes_lines.extend(["", f"Compatibility: {compatibility}",
                            "Source verified by the Reviewer integration workflow.",
                            "Deployment state: not deployed."])
        notes = "\n".join(notes_lines)
        announcement = (
            f"{self.config.repository} 已发布 {tag}。\n"
            f"累计范围：{previous.tag} 至当前 main。\n"
            f"包含 PR：{', '.join(f'#{number}' for number in release_range.pull_requests) or '无'}。\n"
        )
        if release_range.unassociated_commits:
            announcement += "未关联 PR 的提交：\n" + "\n".join(
                f"- {item['subject']}" for item in release_range.unassociated_commits
            ) + "\n"
        announcement += (
            f"兼容性：{compatibility}。源码已由 Reviewer 集成流程核验。\n"
            "部署状态：未部署。"
        )
        request = {"tag": tag, "target_sha": target, "previous_tag": previous.tag,
                   "commits": list(release_range.commits),
                   "pull_requests": list(release_range.pull_requests),
                   "unassociated_commits": list(release_range.unassociated_commits),
                   "notes": notes,
                   "announcement": announcement}
        claim = self.store.claim_pr_effect(effect_key=key, job_key=job["job_key"],
                                           kind="github_release", request=request)
        try:
            actual = (self.github.create_release(tag=tag, target_sha=target, notes=notes)
                      if claim.action == "send" else self.github.read_release(tag))
            if actual is None or actual.target_sha != target:
                raise UnknownEffect("Release readback differs from cumulative main target")
        except Exception as exc:
            self.store.finish_pr_effect(key, status="unknown", response={"error": str(exc)})
            raise
        self.store.finish_pr_effect(key, status="confirmed", response=asdict(actual))
        return self._released(job, actual, request)

    def _released(self, job: dict[str, Any], actual: Any,
                  request: dict[str, Any]) -> dict[str, Any]:
        tag = request["tag"]
        announcement = request["announcement"]
        announce_key = f"announce:{self.config.repository}:{tag}"
        announce_claim = self.store.claim_pr_effect(
            effect_key=announce_key, job_key=job["job_key"], kind="poster_announcement",
            request={"tag": tag, "target_group_id": self.config.release_announcement_group_id,
                     "message": announcement},
        )
        result = {"status": "released", "release": asdict(actual),
                  "previous_tag": request["previous_tag"],
                  "pull_requests": list(request["pull_requests"])}
        if announce_claim.action == "send":
            result["_announcement"] = {"effect_key": announce_key, "message": announcement}
        else:
            effect = self.store.get_pr_effect(announce_key)
            result["announcement"] = {"status": effect["status"] if effect else "unknown"}
        return result

    async def _announce(self, root_id: str, item: dict[str, str]) -> dict[str, Any]:
        key = item["effect_key"]
        if self.announce is None or self.config.release_announcement_group_id is None:
            response = {"error": "Release announcement target is not configured"}
            self.store.finish_pr_effect(key, status="unknown", response=response)
            return {"status": "pending", **response}
        try:
            response = await self.announce(root_id, item["message"])
        except Exception as exc:
            response = {"error": str(exc)}
            self.store.finish_pr_effect(key, status="unknown", response=response)
            return {"status": "pending", **response}
        confirmed = (response.get("status") == "ok"
                     and response.get("outcome") == "confirmed"
                     and bool(response.get("message_id"))
                     and str(response.get("target_group_id"))
                         == str(self.config.release_announcement_group_id))
        self.store.finish_pr_effect(key, status="confirmed" if confirmed else "unknown",
                                    response=response)
        return {"status": "confirmed" if confirmed else "pending", "receipt": response}

    def _operate(self, root_id: str, req: Any) -> dict[str, Any]:
        pr = self.github.get(req.pr_number)
        if pr.cross_repository or pr.base_ref != self.config.base_branch:
            raise PermissionError("PR is outside configured repository workflow")
        work = self._work(pr.number)
        work.mkdir(parents=True, exist_ok=True)
        job = self._job(pr)
        if req.operation in {"inspect", "reconcile"}:
            unresolved = self._reconcile(pr) if req.operation == "reconcile" else [
                e["effect_key"] for e in self._effects(pr.number) if e["status"] in {"sending", "unknown"}]
            checkout = self.github._checkout_path(pr.number)
            evidence = None
            if (checkout / ".git").exists():
                local_head, dirty = self._local(checkout)
                if local_head == pr.head_sha and not dirty:
                    evidence = self._evidence(checkout, pr, job)
            return {"status": "unknown" if unresolved else "ok", "pr": asdict(pr),
                "checkout": str(self.github._checkout_path(pr.number)), "work_record": str(work),
                "jobs": self._jobs(pr.number), "unresolved_effects": unresolved,
                "evidence_decision": evidence}
        if req.operation in {"merge", "release"} and pr.state == "MERGED":
            effect = self.store.get_pr_effect(f"merge:{job['job_key']}")
            actual = self.github.read_merge(pr.number)
            expected = req.expected_head or pr.head_sha
            if actual.merged and actual.head_sha == expected:
                if effect:
                    self.store.finish_pr_effect(effect["effect_key"], status="confirmed", response=asdict(actual))
                self.store.update_pr_job(job["job_key"], state="merged")
                return {"merge": {"status": "merged", **asdict(actual)},
                        **self._release(job, req, actual.merge_sha)}
            raise UnknownEffect("merged PR does not match this evaluated operation")
        if not self._eligible(pr):
            raise ValueError("PR must be open and non-draft")
        if req.expected_head != pr.head_sha:
            raise HeadDrift(req.expected_head, pr.head_sha)
        if self._reconcile(pr):
            raise UnknownEffect("prior PR write requires reconciliation")
        self.store.update_pr_job(job["job_key"], state="running",
                                 data={"ordinary_task_id": root_id})
        path = self.github._checkout_path(pr.number)
        if req.operation == "prepare":
            if (path / ".git").exists():
                local_head, dirty = self._local(path)
                known_heads = {j["head_sha"] for j in self._jobs(pr.number)}
                if local_head not in known_heads:
                    raise ValueError("checkout contains a local commit not recorded as a PR revision")
                if dirty:
                    raise ValueError("checkout has uncommitted work; inspect and preserve it before preparing")
            path = self.github.checkout(pr)
            evidence = self._evidence(path, pr, job)
            self.store.update_pr_job(job["job_key"], state="running",
                                     data={"evidence_decision": evidence})
            base = self.github.prepare_base(pr, path)
            base_head = self.github.runner(
                ["git", "rev-parse", f"refs/remotes/origin/{pr.base_ref}"], cwd=path
            ).stdout.strip()
            self.store.update_pr_job(job["job_key"], state="running",
                                     data={"prepared_base": base_head})
            return {"status": "prepared", "checkout": str(path), "base": asdict(base),
                    "base_head": base_head, "evidence_decision": evidence,
                    "work_record": str(work)}
        local_head, dirty = self._local(path)
        if local_head != pr.head_sha:
            raise HeadDrift(pr.head_sha, local_head)
        if req.operation == "publish":
            if not dirty:
                raise ValueError("publication requires an actual code change")
            return self._publish(pr, self.store.get_pr_job(job["job_key"]), path)
        if req.operation != "merge":
            raise ValueError("unsupported PR operation")
        if dirty:
            raise ValueError("merge requires a clean evaluated checkout")
        current_base = self.github.branch_head(pr.base_ref)
        prepared_base = job["data"].get("prepared_base")
        if not prepared_base:
            raise ValueError("PR must be prepared against main before merge")
        if prepared_base != current_base:
            raise ValueError("main changed since preparation; prepare and assess the integration delta")
        local_base = self.github.runner(
            ["git", "rev-parse", f"refs/remotes/origin/{pr.base_ref}"], cwd=path
        ).stdout.strip()
        if local_base != current_base:
            raise ValueError("local main differs from the evaluated base; prepare again")
        evidence = self._evidence(path, pr, job)
        report = self._report(pr.number, req.report_path, pr.head_sha)
        integration_evidence = self._report_identity(report, head=pr.head_sha, base=current_base)
        self.store.update_pr_job(job["job_key"], state="running",
                                 data={"report": str(report), "evidence_decision": evidence,
                                       "integration_evidence": integration_evidence})
        key = f"merge:{job['job_key']}"
        claim = self.store.claim_pr_effect(effect_key=key, job_key=job["job_key"], kind="github_merge",
            request={"pr_number": pr.number, "head_sha": pr.head_sha,
                     "report": str(report), "evidence_decision": evidence,
                     "integration_evidence": integration_evidence})
        try:
            actual = self.github.merge(pr) if claim.action == "send" else self.github.read_merge(pr.number)
            if not actual.merged or actual.head_sha != pr.head_sha:
                raise UnknownEffect("merge readback differs from evaluated version")
        except Exception as exc:
            self.store.finish_pr_effect(key, status="unknown", response={"error": str(exc)})
            raise
        self.store.finish_pr_effect(key, status="confirmed", response=asdict(actual))
        self.store.update_pr_job(job["job_key"], state="merged", data={"report": str(report)})
        return {"merge": {"status": "merged", **asdict(actual)},
                **self._release(job, req, actual.merge_sha)}

    def _publish(self, pr: PRInfo, job: dict[str, Any], path: Path) -> dict[str, Any]:
        repair_paths = self.github.runner(
            ["git", "status", "--porcelain", "--untracked-files=all"], cwd=path
        ).stdout.splitlines()
        repair_paths = [line[3:] for line in repair_paths if len(line) > 3
                        and line[3:] != ".review/developer-evidence.json"]
        repair_paths = sorted(set(job["data"].get("repair_paths") or []) | set(repair_paths))
        key = f"push:{job['job_key']}"
        claim = self.store.claim_pr_effect(effect_key=key, job_key=job["job_key"], kind="github_push",
            request={"head_sha": pr.head_sha})
        if claim.action != "send":
            raise UnknownEffect("existing publication must be reconciled, not repeated")
        try:
            new_head = self.github.commit_and_push_repair(pr, path, message=f"Reviewer update for PR #{pr.number}")
        except Exception as exc:
            # Record actual local commit identity so a lost push reply is reconcilable.
            try:
                target, _ = self._local(path)
            except Exception:
                target = ""
            self.store.finish_pr_effect(key, status="unknown", response={"error": str(exc), "target_head": target})
            raise
        self.store.finish_pr_effect(key, status="confirmed", response={"target_head": new_head})
        current = self.github.get(pr.number)
        if current.head_sha != new_head:
            raise HeadDrift(new_head, current.head_sha)
        successor = self._job(current)
        self.store.update_pr_job(successor["job_key"], state="running",
            data={"ordinary_task_id": job["data"].get("ordinary_task_id"),
                  "predecessor": job["job_key"], "repair_paths": repair_paths})
        return {"status": "published", "head_sha": new_head,
                "repair_paths": repair_paths,
                "required_evidence_refresh": True}
