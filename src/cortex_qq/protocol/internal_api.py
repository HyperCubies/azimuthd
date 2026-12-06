from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from cortex_qq.operation_models import ExternalTaskRequest, OrdinaryTaskRequest, PROperationRequest
from cortex_qq.protocol.attachments import (
    AttachmentError,
    AttachmentNotFound,
    AttachmentService,
    AttachmentStorageFull,
    AttachmentTransferLimit,
    AttachmentUnavailable,
)
from cortex_qq.protocol.group_behavior import (
    GroupBehaviorStore,
    GroupCandidateStore,
    GroupMemoryReader,
    GroupPublicationClient,
)
from cortex_qq.protocol.c2c import task_controller_actor
from cortex_qq.protocol.client import QQClient
from cortex_qq.protocol.history import load_history
from cortex_qq.protocol.history_images import HistoryImageArchive
from cortex_qq.protocol.identities import signed_message_id
from cortex_qq.protocol.public_pdf import (
    PublicPdfError,
    PublicPdfNotAllowed,
    PublicPdfService,
    PublicPdfTransferLimit,
    PublicPdfUnavailable,
)
from cortex_qq.protocol.social_replies import SocialReaction, reaction_emoji_id
from cortex_qq.protocol.workspace_tuning import WorkspaceTuningStore

if TYPE_CHECKING:
    from cortex_qq.business_store import BusinessStore


VOICE_TRANSCRIPTION_ERROR_KINDS = frozenset(
    {
        "voice_audio_track_missing",
        "voice_connection_failed",
        "voice_dependencies_missing",
        "voice_login_unavailable",
        "voice_no_speech",
        "voice_session_ended",
        "voice_timeout",
        "voice_transcription_unavailable",
    }
)


class GroupFilesRequest(BaseModel):
    model_config = {"extra": "forbid"}
    task_id: str = Field(min_length=1)
    folder_id: str | None = Field(default=None, max_length=512)


class GroupFileDownloadRequest(GroupFilesRequest):
    file_id: str = Field(min_length=1, max_length=512)


class HistoryRequest(BaseModel):
    task_id: str = Field(min_length=1)
    group_id: str | None = None
    source: str = ""
    query: str = ""
    limit: int | None = Field(default=100, ge=1)
    since: float | None = Field(default=None, allow_inf_nan=False)
    until: float | None = Field(default=None, allow_inf_nan=False)
    sender_id: str = ""
    message_id: str = ""

    @model_validator(mode="after")
    def require_forward_time_window(self) -> "HistoryRequest":
        if (
            self.since is not None
            and self.until is not None
            and self.since >= self.until
        ):
            raise ValueError("since must be earlier than until")
        return self


class AttachmentDownloadRequest(BaseModel):
    task_id: str = Field(min_length=1)
    attachment_index: int = Field(ge=1)


class HistoryMediaDownloadRequest(BaseModel):
    task_id: str = Field(min_length=1)
    group_id: str | None = None
    source: str = ""
    message_id: str = Field(min_length=1)
    media_index: int = Field(default=1, ge=1)


class HistoryVoiceTranscribeRequest(HistoryMediaDownloadRequest):
    pass


class ReactionRequest(BaseModel):
    task_id: str = Field(min_length=1)
    reaction: SocialReaction | None = None
    emoji_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    message_id: str | None = None

    @model_validator(mode="after")
    def validate_reaction_selector(self) -> "ReactionRequest":
        if (self.reaction is None) == (self.emoji_id is None):
            raise ValueError("exactly one of reaction or emoji_id is required")
        return self


class PublicPdfDownloadRequest(BaseModel):
    task_id: str = Field(min_length=1)
    url: str = Field(min_length=1)


class GroupCandidateRequest(BaseModel):
    task_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1, max_length=128)
    preview: str = Field(min_length=1)
    based_on_snapshot_id: str = Field(min_length=1)
    adjustment_id: str = Field(min_length=1, max_length=128)
    operation: Literal["add", "replace", "remove"]
    adjustment_markdown: str = ""
    sources: list[str] = Field(default_factory=list, max_length=100)


class GroupCandidatePublishRequest(BaseModel):
    task_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1, max_length=128)
    publication_id: str = Field(min_length=1, max_length=128)


class GroupCandidateConfirmRequest(BaseModel):
    task_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1, max_length=128)


class GroupPublicationResultRequest(BaseModel):
    task_id: str = Field(min_length=1)
    publication_id: str = Field(min_length=1, max_length=128)


class GroupMemoryQueryRequest(BaseModel):
    task_id: str = Field(min_length=1)
    query: str = ""
    qq_id: str = ""
    topic: str = ""
    limit: int = Field(default=20, ge=1, le=100)
    path: str = ""


class GroupStateRequest(BaseModel):
    task_id: str = Field(min_length=1)


class GroupPublishRequest(BaseModel):
    publication_id: str = Field(min_length=1, max_length=128)
    based_on_snapshot_id: str = Field(min_length=1)
    adjustment_id: str = Field(min_length=1, max_length=128)
    operation: Literal["add", "replace", "remove"]
    adjustment_markdown: str = ""
    preview: str = ""
    sources: list[str] = Field(default_factory=list, max_length=100)


class WorkspaceTuningCandidateRequest(BaseModel):
    task_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1, max_length=128)
    preview: str = Field(min_length=1)
    based_on_version_id: str = Field(min_length=1)
    category: Literal["identity", "tone", "nickname", "group-culture", "interaction", "member-specific"]
    content: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list, max_length=100)


class WorkspaceTuningCandidateAction(BaseModel):
    task_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1, max_length=128)


class WorkspaceTuningPublishRequest(WorkspaceTuningCandidateAction):
    publication_id: str = Field(min_length=1, max_length=128)


class WorkspaceTuningPublicationResultRequest(BaseModel):
    task_id: str = Field(min_length=1)
    publication_id: str = Field(min_length=1, max_length=128)


def create_internal_app(
    store: BusinessStore,
    qq: QQClient,
    *,
    bot_qq_id: str,
    attachments: AttachmentService | None = None,
    public_pdfs: PublicPdfService | None = None,
    history_images: HistoryImageArchive | None = None,
    public_group_ids: frozenset[str] = frozenset(),
    public_history_sources: dict[str, dict[str, str]] | None = None,
    public_workspaces: dict[str, Path] | None = None,
    social_reply_group_ids: frozenset[str] = frozenset(),
    controller_owned_group_ids: frozenset[str] = frozenset(),
    controller_owned_workspaces: dict[str, Path] | None = None,
    working_reaction_ids: dict[str, int] | None = None,
    completion_reaction_ids: dict[str, int] | None = None,
    is_native_task_active: Callable[[dict[str, Any]], bool] | None = None,
    is_delivery_owner: Callable[[dict[str, Any]], bool] | None = None,
    transcribe_history_voice: Callable[
        [dict[str, Any], str, str, int], Awaitable[dict[str, Any]]
    ] | None = None,
    group_behavior_store: GroupBehaviorStore | None = None,
    group_candidate_store: GroupCandidateStore | None = None,
    group_memory_reader: GroupMemoryReader | None = None,
    group_publication_client: GroupPublicationClient | None = None,
    group_backstage_group_id: str = "",
    workspace_tuning_store: WorkspaceTuningStore | None = None,
    workspace_tuning_group_id: str = "",
    **_unused: Any,
) -> FastAPI:
    app = FastAPI(title="QQ Agent Controller internal capability API")
    working_reactions = dict(working_reaction_ids or {})
    completion_reactions = dict(completion_reactions_or_empty := (completion_reaction_ids or {}))
    allowed_history_sources = {
        str(group_id): {
            str(alias).strip().casefold(): str(source_group_id)
            for alias, source_group_id in aliases.items()
        }
        for group_id, aliases in (public_history_sources or {}).items()
    }

    def bound_task(
        task_id: str,
        bound_group: str | None,
        *,
        public_only: bool = False,
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        task = store.get_task(task_id)
        if task is None:
            return None, JSONResponse(status_code=404, content={"status": "unknown_task"})
        if bound_group is not None:
            normalized = bound_group.strip()
            if (
                not normalized.isdigit()
                or int(normalized) <= 0
                or normalized != str(task["group_id"])
            ):
                return None, JSONResponse(
                    status_code=403,
                    content={"status": "bound_group_mismatch"},
                )
        if public_only and (
            bound_group is None or str(task["group_id"]) not in public_group_ids
        ):
            return None, JSONResponse(
                status_code=403,
                content={"status": "public_task_required"},
            )
        return task, None

    def history_media_target(
        task: dict[str, Any],
        *,
        bound_group: str | None,
        group_id: str | None,
        source: str,
        message_id: str,
    ) -> tuple[str, str, JSONResponse | None]:
        source_alias = source.strip().casefold()
        task_group = str(task["group_id"])
        catalog_group = str(bound_group or task_group)
        is_public = catalog_group in public_group_ids
        if source_alias and group_id is not None:
            return "", source_alias, JSONResponse(
                status_code=422,
                content={"status": "conflicting_history_source"},
            )
        if source_alias:
            target_group = allowed_history_sources.get(catalog_group, {}).get(
                source_alias, ""
            )
            if not target_group:
                return "", source_alias, JSONResponse(
                    status_code=403,
                    content={"status": "history_source_not_allowed"},
                )
        else:
            target_group = str(group_id or task_group).strip()
        if is_public and target_group != task_group and not source_alias:
            return "", source_alias, JSONResponse(
                status_code=403,
                content={"status": "bound_group_mismatch"},
            )
        if (
            not target_group.isdigit()
            or int(target_group) <= 0
            or not signed_message_id(message_id)
        ):
            return "", source_alias, JSONResponse(
                status_code=422,
                content={"status": "invalid_group_or_message_id"},
            )
        return target_group, source_alias, None

    def backstage_task(task_id: str, bound_group: str | None):
        task, rejection = bound_task(task_id, bound_group)
        if rejection is not None:
            return None, rejection
        if not group_backstage_group_id or str(task["group_id"]) != group_backstage_group_id:
            return None, JSONResponse(status_code=403, content={"status": "group_backstage_required"})
        return task, None

    def workspace_tuning_task(task_id: str, bound_group: str | None):
        task, rejection = bound_task(task_id, bound_group)
        if rejection is not None:
            return None, rejection
        if not workspace_tuning_group_id or str(task["group_id"]) != workspace_tuning_group_id:
            return None, JSONResponse(status_code=403, content={"status": "workspace_tuning_required"})
        return task, None

    @app.post("/internal/mcp/workspace-tuning/state")
    async def workspace_tuning_state(req: GroupStateRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = workspace_tuning_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if workspace_tuning_store is None:
            return JSONResponse(status_code=503, content={"status": "workspace_tuning_unavailable"})
        return {"status": "ok", **workspace_tuning_store.active()}

    @app.post("/internal/mcp/workspace-tuning/candidates")
    async def save_workspace_tuning_candidate(req: WorkspaceTuningCandidateRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        task, rejection = workspace_tuning_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if workspace_tuning_store is None:
            return JSONResponse(status_code=503, content={"status": "workspace_tuning_unavailable"})
        assert task is not None
        try:
            value = req.model_dump(exclude={"task_id", "candidate_id"})
            value["accepted_at"] = float(task["received_at"])
            record = workspace_tuning_store.save_candidate(
                req.candidate_id,
                value,
                task_id=req.task_id,
                message_id=str(task["source_message_id"]),
                sender_id=str(task["sender_id"]),
            )
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"status": "candidate_rejected", "error": str(exc)})
        return {"status": "ok", "candidate": record}

    @app.post("/internal/mcp/workspace-tuning/candidates/confirm")
    async def confirm_workspace_tuning_candidate(req: WorkspaceTuningCandidateAction, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        task, rejection = workspace_tuning_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if workspace_tuning_store is None:
            return JSONResponse(status_code=503, content={"status": "workspace_tuning_unavailable"})
        assert task is not None
        try:
            candidate = workspace_tuning_store.get_candidate(req.candidate_id)
            if candidate is None:
                raise ValueError("unknown candidate")
            created_task_id = str(candidate.get("created", {}).get("task_id") or "")
            created_task = store.get_task(created_task_id) if created_task_id else None
            preview = str(candidate.get("preview") or "")
            preview_delivered = bool(
                created_task
                and created_task.get("state") == "completed"
                and created_task.get("final_message_id")
                and preview
                and preview in str(created_task.get("final_text") or "")
            )
            record = workspace_tuning_store.confirm(
                req.candidate_id,
                task_id=req.task_id,
                message_id=str(task["source_message_id"]),
                sender_id=str(task["sender_id"]),
                accepted_at=float(task["received_at"]),
                preview_delivered=preview_delivered,
            )
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"status": "candidate_confirmation_rejected", "error": str(exc)})
        return {"status": "ok", "candidate": record}

    @app.post("/internal/mcp/workspace-tuning/publish")
    async def publish_workspace_tuning_candidate(req: WorkspaceTuningPublishRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = workspace_tuning_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if workspace_tuning_store is None:
            return JSONResponse(status_code=503, content={"status": "workspace_tuning_unavailable"})
        try:
            status, result = workspace_tuning_store.publish(req.candidate_id, req.publication_id)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"status": "publication_rejected", "error": str(exc)})
        return result if status == 200 else JSONResponse(status_code=status, content=result)

    @app.post("/internal/mcp/workspace-tuning/publication-result")
    async def workspace_tuning_publication_result(req: WorkspaceTuningPublicationResultRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = workspace_tuning_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if workspace_tuning_store is None:
            return JSONResponse(status_code=503, content={"status": "workspace_tuning_unavailable"})
        try:
            status, result = workspace_tuning_store.publication_result(req.publication_id)
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"status": "invalid_publication", "error": str(exc)})
        return result if status == 200 else JSONResponse(status_code=status, content=result)

    @app.get("/internal/group/behavior")
    async def group_behavior_state():
        if group_behavior_store is None:
            return JSONResponse(status_code=404, content={"status": "group_behavior_unavailable"})
        return {"status": "ok", **group_behavior_store.active()}

    @app.post("/internal/group/behavior/publish")
    async def group_behavior_publish(req: GroupPublishRequest):
        if group_behavior_store is None:
            return JSONResponse(status_code=404, content={"status": "group_behavior_unavailable"})
        status, result = group_behavior_store.publish(req.model_dump())
        return result if status == 200 else JSONResponse(status_code=status, content=result)

    @app.get("/internal/group/behavior/publications/{publication_id}")
    async def group_behavior_result(publication_id: str):
        if group_behavior_store is None:
            return JSONResponse(status_code=404, content={"status": "group_behavior_unavailable"})
        status, result = group_behavior_store.publication_result(publication_id)
        return result if status == 200 else JSONResponse(status_code=status, content=result)

    @app.post("/internal/mcp/group/candidates")
    async def save_group_candidate(req: GroupCandidateRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_candidate_store is None:
            return JSONResponse(status_code=503, content={"status": "group_candidate_store_unavailable"})
        try:
            record = group_candidate_store.save(req.candidate_id, req.model_dump(exclude={"task_id", "candidate_id"}))
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"status": "candidate_conflict", "error": str(exc)})
        return {"status": "ok", "candidate": record}

    @app.post("/internal/mcp/group/candidates/confirm")
    async def confirm_group_candidate(req: GroupCandidateConfirmRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        task, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_candidate_store is None:
            return JSONResponse(status_code=503, content={"status": "group_candidate_store_unavailable"})
        assert task is not None
        try:
            record = group_candidate_store.confirm(
                req.candidate_id,
                task_id=req.task_id,
                message_id=str(task["source_message_id"]),
                sender_id=str(task["sender_id"]),
            )
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"status": "candidate_confirmation_rejected", "error": str(exc)})
        return {"status": "ok", "candidate": record}

    @app.post("/internal/mcp/group/publish")
    async def publish_group_candidate(req: GroupCandidatePublishRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_candidate_store is None or group_publication_client is None:
            return JSONResponse(status_code=503, content={"status": "group_publication_unavailable"})
        candidate = group_candidate_store.get(req.candidate_id)
        if candidate is None:
            return JSONResponse(status_code=404, content={"status": "unknown_candidate"})
        if candidate.get("status") != "confirmed":
            return JSONResponse(status_code=409, content={"status": "candidate_not_confirmed"})
        body = {**candidate, "publication_id": req.publication_id}
        try:
            status, result = await group_publication_client.publish(body)
        except Exception as exc:
            return JSONResponse(status_code=502, content={"status": "unknown", "error_kind": type(exc).__name__})
        if status == 200 and result.get("outcome") == "confirmed":
            group_candidate_store.mark_published(req.candidate_id, result)
            return result
        return JSONResponse(status_code=status, content=result)

    @app.post("/internal/mcp/group/state")
    async def read_group_state(req: GroupStateRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_publication_client is None:
            return JSONResponse(status_code=503, content={"status": "group_publication_unavailable"})
        try:
            return await group_publication_client.state()
        except Exception as exc:
            return JSONResponse(status_code=502, content={"status": "unknown", "error_kind": type(exc).__name__})

    @app.post("/internal/mcp/group/publication-result")
    async def read_group_publication_result(req: GroupPublicationResultRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_publication_client is None:
            return JSONResponse(status_code=503, content={"status": "group_publication_unavailable"})
        try:
            status, result = await group_publication_client.result(req.publication_id)
        except Exception as exc:
            return JSONResponse(status_code=502, content={"status": "unknown", "error_kind": type(exc).__name__})
        return result if status == 200 else JSONResponse(status_code=status, content=result)

    @app.post("/internal/mcp/group/memory")
    async def query_group_memory(req: GroupMemoryQueryRequest, bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        _, rejection = backstage_task(req.task_id, bound_group)
        if rejection is not None:
            return rejection
        if group_memory_reader is None:
            return JSONResponse(status_code=503, content={"status": "group_memory_unavailable"})
        try:
            if req.path:
                return {"status": "ok", "result": group_memory_reader.read(req.path)}
            return {"status": "ok", "results": group_memory_reader.query(req.query, qq_id=req.qq_id, topic=req.topic, limit=req.limit)}
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse(status_code=404, content={"status": "group_memory_not_found", "error": str(exc)})

    @app.post("/internal/mcp/reaction")
    async def add_reaction(
        req: ReactionRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            return rejected
        assert task is not None
        group_id = str(task["group_id"])
        is_controller_actor = task_controller_actor(task) is not None
        if bound_group is None or group_id not in social_reply_group_ids:
            return JSONResponse(
                status_code=403,
                content={"status": "social_replies_not_enabled"},
            )
        if is_controller_actor:
            return JSONResponse(
                status_code=422,
                content={"status": "controller_output_part_not_supported"},
            )
        target_message_id = signed_message_id(
            req.message_id or task["source_message_id"]
        )
        if not target_message_id:
            return JSONResponse(
                status_code=422,
                content={"status": "invalid_message_id"},
            )
        request_record = {
            "task_id": req.task_id,
            "reaction": req.reaction,
            "emoji_id": req.emoji_id,
            "message_id": target_message_id,
        }
        store.event(
            "mcp.reaction.request",
            request_record,
            task_id=req.task_id,
            group_id=group_id,
            agent=str(task["agent"]),
        )
        try:
            if target_message_id != str(task["source_message_id"]):
                target = await qq.message_by_id(group_id, target_message_id)
                if target is None:
                    result = {"status": "message_not_found"}
                    store.event(
                        "mcp.reaction.response",
                        result,
                        task_id=req.task_id,
                        group_id=group_id,
                        agent=str(task["agent"]),
                    )
                    return JSONResponse(status_code=404, content=result)
            emoji_id = (
                reaction_emoji_id(req.reaction)
                if req.reaction is not None
                else int(req.emoji_id)
            )
            lifecycle_reaction_ids = {
                476,
                *working_reactions.values(),
                *completion_reactions.values(),
            }
            if req.emoji_id is not None and emoji_id in lifecycle_reaction_ids:
                result = {"status": "lifecycle_reaction_not_allowed"}
                store.event(
                    "mcp.reaction.response",
                    result,
                    task_id=req.task_id,
                    group_id=group_id,
                    agent=str(task["agent"]),
                )
                return JSONResponse(status_code=403, content=result)
            gateway_action = await qq.message_reaction_by_id(
                target_message_id,
                emoji_id=emoji_id,
                set_reaction=True,
            )
            result = {
                "status": "ok",
                "reaction": req.reaction,
                "emoji_id": emoji_id,
                "message_id": target_message_id,
                "gateway_action": gateway_action,
            }
            status_code = 200
        except Exception as exc:
            result = {
                "status": "error",
                "error_kind": type(exc).__name__,
            }
            status_code = 502
        store.event(
            "mcp.reaction.response",
            result,
            task_id=req.task_id,
            group_id=group_id,
            agent=str(task["agent"]),
        )
        if status_code != 200:
            return JSONResponse(status_code=status_code, content=result)
        return result

    @app.post("/internal/mcp/history")
    async def query_history(
        req: HistoryRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            store.event(
                "mcp.history.rejected",
                {"reason": "unknown_task", **req.model_dump()},
            )
            return rejected
        assert task is not None
        source_alias = req.source.strip().casefold()
        task_group = str(task["group_id"])
        catalog_group = str(bound_group or task_group)
        is_public = catalog_group in public_group_ids
        if source_alias and req.group_id is not None:
            return JSONResponse(
                status_code=422,
                content={"status": "conflicting_history_source"},
            )
        if source_alias:
            target_group = allowed_history_sources.get(catalog_group, {}).get(source_alias, "")
            if not target_group:
                return JSONResponse(
                    status_code=403,
                    content={"status": "history_source_not_allowed"},
                )
        else:
            target_group = str(req.group_id or task_group).strip()
            if is_public and target_group != task_group:
                return JSONResponse(
                    status_code=403,
                    content={"status": "bound_group_mismatch"},
                )
        if not target_group.isdigit() or int(target_group) <= 0:
            return JSONResponse(status_code=422, content={"status": "invalid_group_id"})
        request_record = {
            "task_id": req.task_id,
            "group_id": target_group,
            "source": source_alias,
            "query": req.query,
            "limit": req.limit,
            "since": req.since,
            "until": req.until,
            "sender_id": req.sender_id,
            "message_id": req.message_id,
        }
        store.event(
            "mcp.history.request",
            request_record,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        try:
            messages = await load_history(
                qq,
                store,
                bot_qq_id=bot_qq_id,
                group_id=target_group,
                query=req.query,
                limit=req.limit,
                since=req.since,
                until=req.until,
                sender_id=req.sender_id,
                message_id=req.message_id,
            )
            if history_images is not None and str(task.get("agent") or "") != "codex":
                messages = history_images.enrich_messages(target_group, messages)
        except Exception as exc:
            result = {
                "status": "error",
                "group_id": target_group,
                "error_kind": type(exc).__name__,
                "error": str(exc),
            }
            store.event(
                "mcp.history.response",
                result,
                task_id=str(task["task_id"]),
                group_id=str(task["group_id"]),
                agent=str(task["agent"]),
            )
            return JSONResponse(status_code=502, content=result)
        result = {
            "status": "ok",
            "group_id": target_group,
            "source": source_alias,
            "count": len(messages),
            "messages": messages,
        }
        store.event(
            "mcp.history.response",
            result,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        return result

    @app.post("/internal/mcp/attachments/download")
    async def download_attachment(
        req: AttachmentDownloadRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            store.event(
                "mcp.attachment.rejected",
                {"reason": "unknown_task", **req.model_dump()},
            )
            return rejected
        assert task is not None
        if attachments is None:
            return JSONResponse(
                status_code=503, content={"status": "attachment_service_unavailable"}
            )
        request_record = {
            "task_id": req.task_id,
            "attachment_index": req.attachment_index,
        }
        store.event(
            "mcp.attachment.request",
            request_record,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        try:
            result = await attachments.download(task, req.attachment_index)
        except AttachmentNotFound as exc:
            status_code = 404
            result = {"status": "not_found", "error": str(exc)}
        except AttachmentStorageFull as exc:
            status_code = 507
            result = {"status": "insufficient_storage", "error": str(exc)}
        except AttachmentTransferLimit as exc:
            status_code = 413
            result = {"status": "task_transfer_limit", "error": str(exc)}
        except AttachmentUnavailable as exc:
            status_code = 502
            result = {"status": "source_unavailable", "error": str(exc)}
        except AttachmentError as exc:
            status_code = 500
            result = {"status": "error", "error_kind": type(exc).__name__, "error": str(exc)}
        except Exception as exc:
            status_code = 502
            result = {"status": "error", "error_kind": type(exc).__name__, "error": str(exc)}
        else:
            status_code = 200
        store.event(
            "mcp.attachment.response",
            result,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        if status_code != 200:
            return JSONResponse(status_code=status_code, content=result)
        return result

    async def group_file_operation(req, bound_group, download=False):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            return rejected
        if attachments is None:
            return JSONResponse(status_code=503, content={"status": "attachment_service_unavailable"})
        try:
            if download:
                result = await attachments.download_group_file(task, req.file_id, req.folder_id)
            else:
                result = await attachments.list_group_files(task, req.folder_id)
        except AttachmentNotFound:
            return JSONResponse(status_code=404, content={"status": "file_not_found"})
        except AttachmentTransferLimit:
            return JSONResponse(status_code=413, content={"status": "task_transfer_limit"})
        except AttachmentStorageFull:
            return JSONResponse(status_code=507, content={"status": "insufficient_storage"})
        except Exception as exc:
            return JSONResponse(status_code=502, content={"status": "group_file_operation_failed", "error_kind": type(exc).__name__})
        store.event("mcp.group_file.download" if download else "mcp.group_file.list",
            {"folder_id": req.folder_id, "file_id": getattr(req, "file_id", None), "status": result["status"]},
            task_id=str(task["task_id"]), group_id=str(task["group_id"]), agent=str(task["agent"]))
        return result

    @app.post("/internal/mcp/group-files/list")
    async def list_group_files(req: GroupFilesRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        return await group_file_operation(req, bound_group)

    @app.post("/internal/mcp/group-files/download")
    async def download_group_file(req: GroupFileDownloadRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group")):
        return await group_file_operation(req, bound_group, download=True)

    @app.post("/internal/mcp/history-media/download")
    async def download_history_media(
        req: HistoryMediaDownloadRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            store.event(
                "mcp.history_media.rejected",
                {"reason": "unknown_task", **req.model_dump()},
            )
            return rejected
        assert task is not None
        if attachments is None:
            return JSONResponse(
                status_code=503, content={"status": "attachment_service_unavailable"}
            )
        message_id = signed_message_id(req.message_id)
        target_group, source_alias, rejected = history_media_target(
            task,
            bound_group=bound_group,
            group_id=req.group_id,
            source=req.source,
            message_id=message_id,
        )
        if rejected is not None:
            return rejected
        request_record = {
            "task_id": req.task_id,
            "source_group_id": target_group,
            "source": source_alias,
            "source_message_id": message_id,
            "media_index": req.media_index,
        }
        store.event(
            "mcp.history_media.request",
            request_record,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        try:
            result = await attachments.download_history(
                task,
                source_group_id=target_group,
                source_message_id=message_id,
                media_index=req.media_index,
            )
        except AttachmentNotFound as exc:
            status_code = 404
            result = {"status": "not_found", "error": str(exc)}
        except AttachmentStorageFull as exc:
            status_code = 507
            result = {"status": "insufficient_storage", "error": str(exc)}
        except AttachmentTransferLimit as exc:
            status_code = 413
            result = {"status": "task_transfer_limit", "error": str(exc)}
        except AttachmentUnavailable as exc:
            status_code = 502
            result = {"status": "source_unavailable", "error": str(exc)}
        except AttachmentError as exc:
            status_code = 500
            result = {
                "status": "error",
                "error_kind": type(exc).__name__,
                "error": str(exc),
            }
        except Exception as exc:
            status_code = 502
            result = {
                "status": "error",
                "error_kind": type(exc).__name__,
                "error": str(exc),
            }
        else:
            status_code = 200
            result = {
                **result,
                "source": source_alias,
                "source_group_id": target_group,
            }
        store.event(
            "mcp.history_media.response",
            result,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        if status_code != 200:
            return JSONResponse(status_code=status_code, content=result)
        return result

    @app.post("/internal/mcp/history-voice/transcribe")
    async def transcribe_history_voice_route(
        req: HistoryVoiceTranscribeRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group)
        if rejected is not None:
            return rejected
        assert task is not None
        if transcribe_history_voice is None:
            return JSONResponse(
                status_code=503,
                content={"status": "voice_transcription_unavailable"},
            )
        message_id = signed_message_id(req.message_id)
        target_group, source_alias, rejected = history_media_target(
            task,
            bound_group=bound_group,
            group_id=req.group_id,
            source=req.source,
            message_id=message_id,
        )
        if rejected is not None:
            return rejected
        request_record = {
            "source_group_id": target_group,
            "source": source_alias,
            "source_message_id": message_id,
            "media_index": req.media_index,
        }
        store.event(
            "mcp.history_voice.request",
            request_record,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        try:
            result = await transcribe_history_voice(
                task, target_group, message_id, req.media_index
            )
            if task.get('agent') == 'agy' and result.get('status') == 'native_audio':
                response = {**result, 'source_group_id': target_group,
                            'source_message_id': message_id, 'media_index': req.media_index}
                store.event('mcp.history_voice.response', response,
                    task_id=str(task['task_id']), group_id=str(task['group_id']), agent='agy')
                return response
            text = str(result.get("text") or "").strip()
            if result.get("status") != "ok" or not text:
                raise RuntimeError("voice_no_speech")
            response = {
                "status": "ok",
                "source": "Codex实时语音",
                "text": text,
                "source_group_id": target_group,
                "source_message_id": message_id,
                "media_index": req.media_index,
                "idempotent": bool(result.get("idempotent")),
            }
            status_code = 200
        except AttachmentNotFound:
            status_code = 404
            response = {"status": "not_found"}
        except AttachmentStorageFull:
            status_code = 507
            response = {"status": "insufficient_storage"}
        except AttachmentTransferLimit:
            status_code = 413
            response = {"status": "task_transfer_limit"}
        except AttachmentUnavailable:
            status_code = 502
            response = {"status": "source_unavailable"}
        except Exception as exc:
            error_kind = str(exc)
            if error_kind not in VOICE_TRANSCRIPTION_ERROR_KINDS:
                error_kind = type(exc).__name__
            status_code = 502
            response = {
                "status": "transcription_unavailable",
                "error_kind": error_kind,
            }
        store.event(
            "mcp.history_voice.response",
            response,
            task_id=str(task["task_id"]),
            group_id=str(task["group_id"]),
            agent=str(task["agent"]),
        )
        if status_code != 200:
            return JSONResponse(status_code=status_code, content=response)
        return response

    @app.post("/internal/mcp/public-pdf/download")
    async def download_public_pdf(
        req: PublicPdfDownloadRequest,
        bound_group: str | None = Header(default=None, alias="X-QQ-Agent-Bound-Group"),
    ):
        task, rejected = bound_task(req.task_id, bound_group, public_only=True)
        if rejected is not None:
            return rejected
        if public_pdfs is None:
            return JSONResponse(status_code=503, content={"status": "public_pdf_service_unavailable"})
        assert task is not None
        try:
            return await public_pdfs.download(task, req.url)
        except PublicPdfNotAllowed as exc:
            return JSONResponse(status_code=403, content={"status": "not_allowed", "error": str(exc)})
        except PublicPdfTransferLimit as exc:
            return JSONResponse(status_code=413, content={"status": "task_transfer_limit", "error": str(exc)})
        except PublicPdfUnavailable as exc:
            return JSONResponse(status_code=502, content={"status": "source_unavailable", "error": str(exc)})
        except PublicPdfError as exc:
            return JSONResponse(status_code=500, content={"status": "error", "error": str(exc)})

    return app
