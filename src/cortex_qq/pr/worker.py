from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable

from cortex_qq.configs import PRWorkflowConfig
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from cortex_qq.business_store import BusinessStore

from cortex_qq.pr.ci import CIConfigError, CICheckResult, CIRun, run_ci
from cortex_qq.pr.github import GitHubAdapter, HeadDrift, MergeReadback, PlatformError, PRInfo, UnknownEffect
from cortex_qq.pr.materials import AdmittedMaterials, MaterialAdmissionError, admit_materials
from cortex_qq.pr.review import CodexReviewer, ReviewError, ReviewItem, ReviewResult, Reviewer


_RESUME = re.compile(
    r"^reviewer\s+resume\s+#?(\d+)(?:\s+([0-9a-f]{7,40}))?\s*$", re.IGNORECASE
)


class PRWorker:
    """One serial exact-head reviewer/repairer/merger for one repository."""

    def __init__(
        self,
        config: PRWorkflowConfig,
        *,
        project: str,
        authorized_sender: str,
        codex_executable: str | Path,
        review_skill: str | Path | None = None,
        store: BusinessStore,
        qq: Any,
        github: Any | None = None,
        reviewer: Reviewer | None = None,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.project = project
        self.authorized_sender = authorized_sender
        self.store = store
        self.qq = qq
        self.github = github or GitHubAdapter(config.repository, config.checkout_root)
        self.reviewer = reviewer or CodexReviewer(
            codex_executable,
            timeout_seconds=config.review_timeout_seconds,
            review_skill=review_skill,
        )
        self._sleep = sleeper
        self._clock = clock
        self._generation = 0

    async def run(self) -> None:
        """Run forever; contain iteration errors so QQ remains independent."""

        self._generation += 1
        self.store.set_pr_worker_liveness(
            worker_id="pr-worker", state="running", generation=self._generation
        )
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                self.store.set_pr_worker_liveness(
                    worker_id="pr-worker",
                    state="cancelled",
                    generation=self._generation,
                )
                raise
            except Exception as exc:
                error = {"error_kind": type(exc).__name__, "error": str(exc)}
                self.store.event("pr.worker.iteration_failed", error)
                self.store.set_pr_worker_liveness(
                    worker_id="pr-worker",
                    state="iteration_failed",
                    generation=self._generation,
                    error=error,
                )
            await self._sleep(self.config.poll_interval_seconds)

    async def run_once(self) -> None:
        self.store.set_pr_worker_liveness(
            worker_id="pr-worker", state="polling", generation=self._generation
        )
        prs = await asyncio.to_thread(self.github.list_open, self.config.base_branch)
        for pr in prs:
            if pr.draft or pr.base_ref != self.config.base_branch:
                continue
            self.store.supersede_pr_heads(
                self.config.repository, pr.number, pr.head_sha
            )
            self.store.discover_pr_job(
                repository=self.config.repository,
                pr_number=pr.number,
                head_sha=pr.head_sha,
                head_ref=pr.head_ref,
                base_ref=pr.base_ref,
                data={"title": pr.title, "url": pr.url},
            )
        job = self.store.claim_pr_job(now=self._clock())
        if job is None:
            self.store.set_pr_worker_liveness(
                worker_id="pr-worker", state="idle", generation=self._generation
            )
            return
        self.store.set_pr_worker_liveness(
            worker_id="pr-worker", state="working", generation=self._generation
        )
        try:
            await self._process(job)
        except asyncio.CancelledError:
            raise
        except HeadDrift as exc:
            self.store.update_pr_job(
                job["job_key"],
                state="superseded",
                data={"head_drift": {"expected": exc.expected, "actual": exc.actual}},
            )
            self.store.event(
                "pr.job.head_drift",
                {
                    "job_key": job["job_key"],
                    "expected": exc.expected,
                    "actual": exc.actual,
                },
            )
        except PlatformError as exc:
            await self._platform_failure(job, exc)
        except Exception as exc:
            await self._technical_block(
                job,
                reason=f"unhandled {type(exc).__name__}: {exc}",
                kind="technical_exhaustion",
            )

    def _pr_from_job(self, job: dict[str, Any]) -> PRInfo:
        data = job["data"]
        return PRInfo(
            number=int(job["pr_number"]),
            head_sha=str(job["head_sha"]),
            head_ref=str(job["head_ref"]),
            base_ref=str(job["base_ref"]),
            title=str(data.get("title") or ""),
            url=str(data.get("url") or ""),
        )

    async def _process(self, job: dict[str, Any]) -> None:
        pr = self._pr_from_job(job)
        current = await asyncio.to_thread(self.github.get, pr.number)
        if current.state != "OPEN":
            readback = await asyncio.to_thread(self.github.read_merge, pr.number)
            state = (
                "merged"
                if readback.merged and readback.head_sha == pr.head_sha
                else "superseded"
            )
            merge_effect = self.store.get_pr_effect(f"merge:{job['job_key']}")
            if (
                state == "merged"
                and merge_effect is not None
                and merge_effect["status"] in {"sending", "unknown"}
            ):
                self.store.finish_pr_effect(
                    str(merge_effect["effect_key"]),
                    status="confirmed",
                    response={
                        "merge_sha": readback.merge_sha,
                        "restart_readback": True,
                    },
                )
            self.store.update_pr_job(job["job_key"], state=state)
            return
        if current.head_sha != pr.head_sha:
            raise HeadDrift(pr.head_sha, current.head_sha)
        await self._status(job, "pending", "Reviewer is evaluating this exact PR head")
        checkout = await asyncio.to_thread(self.github.checkout, pr)
        try:
            materials = await asyncio.to_thread(
                admit_materials, checkout, expected_project=self.project
            )
        except MaterialAdmissionError as exc:
            await self._technical_block(
                job,
                reason=f"workflow admission {exc.code}: {exc.detail}",
                kind="workflow_blocked",
            )
            return
        base = await asyncio.to_thread(self.github.prepare_base, pr, checkout)
        if not base.up_to_date:
            review = ReviewResult(
                outcome="repair",
                summary=(
                    "The PR head must incorporate the latest base before exact-head review."
                ),
                items=(
                    ReviewItem(
                        "BASE",
                        "fail",
                        base.detail or "base is not an ancestor of the PR head",
                        "resolve mechanical overlap inside the PR lane",
                    ),
                ),
                repair_instructions=(
                    "Resolve the current Git merge conflicts while preserving the admitted "
                    "taskbook and accepted behavior."
                    if base.conflicted
                    else "Commit the already prepared clean base merge."
                ),
            )
            await self._repair_or_park(
                job,
                pr,
                checkout,
                materials,
                review,
                CIRun(True, ()),
                run_reviewer=base.conflicted,
            )
            return
        try:
            ci = await asyncio.to_thread(
                run_ci,
                checkout,
                default_timeout_seconds=self.config.ci_timeout_seconds,
            )
        except CIConfigError as exc:
            ci = CIRun(
                False,
                (
                    CICheckResult(
                        name="review-ci-config",
                        argv=(),
                        passed=False,
                        returncode=None,
                        elapsed_seconds=0,
                        stdout="",
                        stderr=str(exc),
                        output_sha256="",
                    ),
                ),
            )
        if not ci.passed:
            review = ReviewResult(
                outcome="repair",
                summary="Repository-declared CI did not pass.",
                items=tuple(
                    ReviewItem(
                        f"CI-{item.name}",
                        "fail",
                        f"returncode={item.returncode}; sha256={item.output_sha256}",
                        item.stderr[-2000:] or item.stdout[-2000:] or "check failed",
                    )
                    for item in ci.checks
                    if not item.passed
                ),
                repair_instructions="Repair every failed repository CI check without changing the admitted authority.",
            )
            await self._repair_or_park(job, pr, checkout, materials, review, ci)
            return
        try:
            review = await asyncio.to_thread(
                self.reviewer.review,
                checkout,
                materials,
                ci,
                decision=str(job["data"].get("decision_response") or "") or None,
            )
        except ReviewError as exc:
            raise PlatformError(str(exc)) from exc
        taskbook_inputs = "\n".join(
            item.content
            for item in materials.required_inputs
            if "taskbook" in item.role
        )
        required_items = set(
            re.findall(
                r"\|\s*(A-\d+)\s*\|",
                materials.taskbook + "\n" + taskbook_inputs,
            )
        )
        reviewed_items = {item.item_id for item in review.items}
        missing_items = sorted(required_items - reviewed_items)
        if missing_items:
            review = ReviewResult(
                outcome="repair",
                summary="Structured review omitted taskbook acceptance items.",
                items=review.items
                + tuple(
                    ReviewItem(
                        item,
                        "fail",
                        "missing from structured review",
                        "review item map incomplete",
                    )
                    for item in missing_items
                ),
                repair_instructions="Re-review and provide evidence for every taskbook acceptance item.",
            )
        if review.outcome == "pass":
            await self._merge(job, pr, review)
        elif review.outcome == "repair":
            await self._repair_or_park(job, pr, checkout, materials, review, ci)
        elif review.outcome == "decision":
            await self._wait_for_decision(job, review)
        else:
            await self._technical_block(
                job, reason=review.summary, kind="technical_exhaustion"
            )

    async def _status(self, job: dict[str, Any], state: str, description: str) -> None:
        effect_key = f"status:{job['job_key']}:{state}:{description}"
        claim = self.store.claim_pr_effect(
            effect_key=effect_key,
            job_key=job["job_key"],
            kind="github_status",
            request={
                "head_sha": job["head_sha"],
                "state": state,
                "description": description,
            },
        )
        if claim.action == "confirmed":
            return
        if claim.action == "reconcile":
            actual = await asyncio.to_thread(self.github.read_status, job["head_sha"])
            if actual == state:
                self.store.finish_pr_effect(
                    effect_key,
                    status="confirmed",
                    response={"state": actual, "readback": True},
                )
                return
            raise UnknownEffect(
                f"commit status outcome remains unknown for {job['job_key']}"
            )
        try:
            await asyncio.to_thread(
                self.github.set_status,
                job["head_sha"],
                state=state,
                description=description,
            )
        except Exception as exc:
            self.store.finish_pr_effect(
                effect_key,
                status="unknown",
                response={"error_kind": type(exc).__name__, "error": str(exc)},
            )
            raise
        self.store.finish_pr_effect(
            effect_key, status="confirmed", response={"state": state}
        )

    async def _repair_or_park(
        self,
        job: dict[str, Any],
        pr: PRInfo,
        checkout: Path,
        materials: AdmittedMaterials,
        review: ReviewResult,
        ci: CIRun,
        *,
        run_reviewer: bool = True,
    ) -> None:
        repair_count = int(job["repair_count"])
        if repair_count >= self.config.max_repairs:
            await self._technical_block(
                job, reason=review.summary, kind="technical_exhaustion"
            )
            return
        if run_reviewer:
            await asyncio.to_thread(
                self.reviewer.repair, checkout, materials, review, ci
            )
        new_head = await asyncio.to_thread(
            self.github.commit_and_push_repair,
            pr,
            checkout,
            message=f"Reviewer repair for PR #{pr.number}",
        )
        self.store.update_pr_job(
            job["job_key"],
            state="repaired",
            repair_count=repair_count + 1,
            data={"repair_head": new_head, "review": review.as_dict()},
        )
        new_pr = replace(pr, head_sha=new_head)
        next_job = self.store.discover_pr_job(
            repository=self.config.repository,
            pr_number=new_pr.number,
            head_sha=new_pr.head_sha,
            head_ref=new_pr.head_ref,
            base_ref=new_pr.base_ref,
            data={
                "title": new_pr.title,
                "url": new_pr.url,
                "repaired_from": pr.head_sha,
            },
        )
        self.store.update_pr_job(
            next_job["job_key"], state="discovered", repair_count=repair_count + 1
        )
        self.store.event(
            "pr.job.repaired",
            {
                "job_key": job["job_key"],
                "new_head": new_head,
                "repair_count": repair_count + 1,
            },
        )

    async def _merge(
        self, job: dict[str, Any], pr: PRInfo, review: ReviewResult
    ) -> None:
        current = await asyncio.to_thread(self.github.get, pr.number)
        if current.head_sha != pr.head_sha:
            raise HeadDrift(pr.head_sha, current.head_sha)
        effect_key = f"merge:{job['job_key']}"
        claim = self.store.claim_pr_effect(
            effect_key=effect_key,
            job_key=job["job_key"],
            kind="github_merge",
            request={"pr_number": pr.number, "head_sha": pr.head_sha},
        )
        readback: MergeReadback
        if claim.action == "confirmed":
            readback = await asyncio.to_thread(self.github.read_merge, pr.number)
        elif claim.action == "reconcile":
            readback = await asyncio.to_thread(self.github.read_merge, pr.number)
            if not readback.merged or readback.head_sha != pr.head_sha:
                raise UnknownEffect(
                    f"merge outcome remains unknown for {job['job_key']}"
                )
            self.store.finish_pr_effect(
                effect_key,
                status="confirmed",
                response={"merge_sha": readback.merge_sha, "readback": True},
            )
        else:
            try:
                readback = await asyncio.to_thread(self.github.merge, pr)
            except UnknownEffect as exc:
                self.store.finish_pr_effect(
                    effect_key,
                    status="unknown",
                    response={"error_kind": type(exc).__name__, "error": str(exc)},
                )
                raise
            except Exception as exc:
                self.store.finish_pr_effect(
                    effect_key,
                    status="failed",
                    response={"error_kind": type(exc).__name__, "error": str(exc)},
                )
                raise
            self.store.finish_pr_effect(
                effect_key,
                status="confirmed",
                response={"merge_sha": readback.merge_sha},
            )
        if not readback.merged or readback.head_sha != pr.head_sha:
            raise UnknownEffect("merge readback does not match evaluated head")
        self.store.update_pr_job(
            job["job_key"],
            state="merged",
            data={"merge_sha": readback.merge_sha, "review": review.as_dict()},
        )
        await self._status(job, "success", "Reviewer merged the evaluated exact head")
        self.store.event(
            "pr.job.merged",
            {"job_key": job["job_key"], "merge_sha": readback.merge_sha},
        )

    async def _wait_for_decision(
        self, job: dict[str, Any], review: ReviewResult
    ) -> None:
        self.store.update_pr_job(
            job["job_key"], state="waiting_decision", data={"review": review.as_dict()}
        )
        options = "\n".join(
            f"{index}. {option}"
            for index, option in enumerate(review.decision_options, 1)
        )
        message = (
            f"[Reviewer PR 决策请求 {self.config.repository}#{job['pr_number']}@{job['head_sha'][:12]}]\n"
            f"{review.decision_question}\n{options}\n"
            "请直接回复本消息；未关联、发送者不符或 PR head 已变化的回复不会生效。"
        )
        message_id = await self._notice(job, "semantic_decision", message)
        if message_id:
            self.store.register_pr_decision(
                notice_message_id=message_id,
                job_key=job["job_key"],
                group_id=self.config.group_id,
                sender_id=self.authorized_sender,
                head_sha=job["head_sha"],
            )

    async def _technical_block(
        self, job: dict[str, Any], *, reason: str, kind: str
    ) -> None:
        self.store.update_pr_job(
            job["job_key"], state="blocked_technical", data={"blocked_reason": reason}
        )
        try:
            await self._status(job, "failure", "Reviewer retained this blocked PR head")
        except Exception as exc:
            self.store.event(
                "pr.status.exception",
                {
                    "job_key": job["job_key"],
                    "error_kind": type(exc).__name__,
                    "error": str(exc),
                },
            )
        await self._notice(
            job,
            kind,
            (
                f"[Reviewer PR 状态 {self.config.repository}#{job['pr_number']}@{job['head_sha'][:12]}]\n"
                "自动处理已耗尽或缺少可自动恢复的前提；PR 仍由 Reviewer 保留，不退回原开发。\n"
                f"阻塞原因：{reason[:1500]}\n"
                f"前提变化后可发送：reviewer resume #{job['pr_number']} {job['head_sha'][:12]}"
            ),
        )
        self.store.event(
            "pr.job.blocked_technical",
            {"job_key": job["job_key"], "kind": kind, "reason": reason},
        )

    async def _platform_failure(self, job: dict[str, Any], exc: Exception) -> None:
        failures = int(job["platform_failure_count"]) + 1
        error = {"error_kind": type(exc).__name__, "error": str(exc)}
        if failures < self.config.max_platform_failures:
            backoff = min(
                self.config.retry_backoff_seconds * (2 ** (failures - 1)),
                self.config.retry_backoff_seconds * 8,
            )
            self.store.update_pr_job(
                job["job_key"],
                state="waiting_retry",
                platform_failure_count=failures,
                next_attempt_at=self._clock() + backoff,
                data={"platform_error": error},
            )
            self.store.event(
                "pr.job.platform_retry",
                {
                    "job_key": job["job_key"],
                    "attempt": failures,
                    "backoff_seconds": backoff,
                    **error,
                },
            )
            return
        job = {**job, "platform_failure_count": failures}
        self.store.update_pr_job(
            job["job_key"],
            platform_failure_count=failures,
            state="running",
            data={"platform_error": error},
        )
        await self._technical_block(
            job,
            reason=f"platform recovery exhausted: {exc}",
            kind="platform_exhaustion",
        )

    async def _notice(self, job: dict[str, Any], kind: str, message: str) -> str | None:
        notice_key = f"{kind}:{job['job_key']}"
        reserved = self.store.reserve_pr_notice(
            notice_key=notice_key,
            job_key=job["job_key"],
            kind=kind,
            detail={"message": message},
        )
        if not reserved:
            return None
        try:
            result = await self.qq.send_canonical_group(self.config.group_id, message)
            message_id = str(result.get("message_id") or "").strip()
            if not message_id:
                raise RuntimeError("QQ notice response lacks message_id")
        except Exception as exc:
            self.store.finish_pr_notice(notice_key, status="unknown")
            self.store.event(
                "pr.notice.unknown",
                {
                    "notice_key": notice_key,
                    "error_kind": type(exc).__name__,
                    "error": str(exc),
                },
                group_id=self.config.group_id,
            )
            return None
        self.store.finish_pr_notice(
            notice_key, status="confirmed", message_id=message_id
        )
        return message_id

    @staticmethod
    def _reply_to(inbound: dict[str, Any]) -> str:
        metadata = inbound.get("metadata")
        parts = metadata.get("parts") if isinstance(metadata, dict) else None
        if not isinstance(parts, list):
            return ""
        replies = [
            str(part.get("message_id") or "").strip()
            for part in parts
            if isinstance(part, dict) and part.get("type") == "reply"
        ]
        return replies[0] if len(replies) == 1 else ""

    async def accept_inbound(self, inbound: dict[str, Any]) -> bool:
        """Consume only an exact decision reply or explicit blocked-head resume."""

        group_id = str(inbound.get("chat_id") or "").strip()
        sender_id = str(inbound.get("sender_id") or "").strip()
        message_id = str(inbound.get("message_id") or "").strip()
        content = str(inbound.get("content") or "").strip()
        if (
            group_id != self.config.group_id
            or sender_id != self.authorized_sender
            or not message_id
            or not content
        ):
            return False
        reply_to = self._reply_to(inbound)
        if reply_to:
            waiting = self.store.get_pr_decision(reply_to)
            if waiting is None or waiting.get("state") != "waiting":
                return False
            job = self.store.get_pr_job(str(waiting["job_key"]))
            if job is None:
                return False
            current = await asyncio.to_thread(self.github.get, int(job["pr_number"]))
            if current.head_sha != job["head_sha"]:
                self.store.supersede_pr_heads(
                    self.config.repository, int(job["pr_number"]), current.head_sha
                )
            accepted = self.store.accept_pr_decision(
                reply_to=reply_to,
                group_id=group_id,
                sender_id=sender_id,
                response_message_id=message_id,
                response_text=content,
                current_head_sha=current.head_sha,
            )
            if accepted:
                self.store.event(
                    "pr.decision.accepted",
                    {
                        "job_key": accepted,
                        "reply_to": reply_to,
                        "message_id": message_id,
                    },
                    group_id=group_id,
                )
                return True
            return False
        match = _RESUME.fullmatch(content)
        if match is None:
            return False
        pr_number = int(match.group(1))
        requested_head = (match.group(2) or "").lower()
        current = await asyncio.to_thread(self.github.get, pr_number)
        if requested_head and not current.head_sha.startswith(requested_head):
            return False
        job_key = self.store.pr_job_key(
            self.config.repository, pr_number, current.head_sha
        )
        resumed = self.store.resume_pr_job(job_key)
        if resumed:
            self.store.event(
                "pr.job.resumed",
                {"job_key": job_key, "message_id": message_id},
                group_id=group_id,
            )
        return resumed
