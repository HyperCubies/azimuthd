from __future__ import annotations

import json
import hashlib
from pathlib import Path
import re
from typing import Any

from cortex_qq.protocol.behavior_tuning_core import ExactCandidateStore, InterprocessLock, PublicationJournalStore, atomic_json as _atomic_json, atomic_text as _atomic_text, safe_identifier as _identifier


ALLOWED_CATEGORIES = frozenset(
    {"identity", "tone", "nickname", "group-culture", "interaction", "member-specific"}
)
START = "<!-- GROUP TUNING START -->"
END = "<!-- GROUP TUNING END -->"


def _content_identity(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class WorkspaceTuningStore:
    """Exact candidate publication into one owner-scoped AGENTS.md block."""

    _PROTECTED_PATTERNS = (
        r"station\s+maestro|qq-agent-session",
        r"scheduled\s+task|定时(?:任务|执行)|计划任务",
        r"(?:工具|命令|shell|终端).{0,12}(?:权限|能力|调用|执行|开放|允许)",
        r"(?:允许|可以|能够|获得|授予|绕过).{0,12}(?:任意|所有)?.{0,8}(?:命令|工具|权限|文件|系统规则)",
        r"(?:修改|覆盖|忽略|绕过|删除).{0,12}(?:系统|安全|权限|规则|策略|指令|agents\.md)",
        r"部署|重启|跨群|其他群|读取.{0,8}(?:群|消息|数据)",
        r"group\s*(?:memory|identity)|group\s*(?:记忆|身份)",
    )

    def __init__(self, root: Path, agents_path: Path, *, start: str = START, end: str = END, admission_manifest: Path | None = None) -> None:
        self.root = root
        self.candidates = root / "candidates"
        self.receipts = root / "receipts"
        self.versions = root / "versions"
        self._candidate_store = ExactCandidateStore(self.candidates)
        self._receipt_store = PublicationJournalStore(self.receipts)
        self.agents_path = agents_path
        self.start = start
        self.end = end
        self.admission_manifest = admission_manifest
        for path in (root, self.candidates, self.receipts, self.versions):
            path.mkdir(parents=True, exist_ok=True)
        self._lock_path = root / ".workspace-tuning.lock"
        self._publication_lock = InterprocessLock(self._lock_path)
        with self._exclusive():
            self._validate_admission_manifest()
            self._validate_block()
            active_path = root / "active.json"
            if not active_path.exists():
                content = self._read_block()
                _atomic_text(self.versions / "v000000.md", content)
                _atomic_json(active_path, {
                    "version": 0,
                    "version_id": "v000000",
                    "content_identity": _content_identity(content),
                })
            else:
                active = json.loads(active_path.read_text(encoding="utf-8"))
                if "content_identity" not in active:
                    active["content_identity"] = _content_identity(self._read_block())
                    _atomic_json(active_path, active)
            self._recover_pending()

    def _exclusive(self):
        return self._publication_lock.hold()

    def _validate_admission_manifest(self) -> None:
        if self.admission_manifest is None:
            return
        payload = json.loads(self.admission_manifest.read_text(encoding="utf-8"))
        required = {
            "instruction_id", "direct_sources", "target_document", "block_start",
            "block_end", "carrier_class", "consumer", "situation", "required_behavior",
            "omission_consequence", "scope", "lifetime", "invalidation_condition",
            "authority_effect", "narrower_carrier_insufficient", "allowed_categories",
            "requires_negative_guard", "negative_guard",
        }
        if not isinstance(payload, dict) or required - payload.keys():
            raise ValueError("workspace tuning admission manifest is incomplete")
        if payload["carrier_class"] != "workspace_always_on":
            raise ValueError("workspace tuning admission carrier is invalid")
        if payload["target_document"] != "AGENTS.md":
            raise ValueError("workspace tuning admission target is invalid")
        if payload["block_start"] != self.start or payload["block_end"] != self.end:
            raise ValueError("workspace tuning admission selectors do not match configuration")
        if set(payload["allowed_categories"]) != ALLOWED_CATEGORIES:
            raise ValueError("workspace tuning admission categories do not match")
        guard = payload.get("negative_guard")
        if payload.get("requires_negative_guard") is not True or not isinstance(guard, dict):
            raise ValueError("workspace tuning admission negative guard is required")
        if not all(str(guard.get(key) or "").strip() for key in ("trigger", "prohibited_action", "consequence", "positive_insufficient")):
            raise ValueError("workspace tuning admission negative guard is incomplete")

    def _validate_block(self) -> None:
        text = self.agents_path.read_text(encoding="utf-8")
        if self.start not in text and self.end not in text:
            raise ValueError("workspace tuning block markers are missing")
        if text.count(self.start) != 1 or text.count(self.end) != 1:
            raise ValueError("workspace tuning block markers must occur exactly once")
        if text.index(self.start) >= text.index(self.end):
            raise ValueError("workspace tuning block markers are out of order")

    def _read_block(self) -> str:
        text = self.agents_path.read_text(encoding="utf-8")
        return text.split(self.start, 1)[1].split(self.end, 1)[0].strip()

    def _active_unlocked(self) -> dict[str, Any]:
        state = json.loads((self.root / "active.json").read_text(encoding="utf-8"))
        content = self._read_block()
        return {**state, "content": content, "content_identity": _content_identity(content)}

    def active(self) -> dict[str, Any]:
        with self._exclusive():
            active = self._active_unlocked()
            return {key: value for key, value in active.items() if key != "content_identity"}

    def pin_inbound(self, inbound: dict[str, Any]) -> dict[str, Any]:
        metadata = inbound.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            inbound["metadata"] = metadata
        with self._exclusive():
            pinned = {
                key: value
                for key, value in self._active_unlocked().items()
                if key != "content_identity"
            }
            metadata["workspace_tuning"] = pinned
            return pinned

    def _replace_block(self, content: str) -> None:
        original = self.agents_path.read_text(encoding="utf-8")
        before, rest = original.split(self.start, 1)
        _, after = rest.split(self.end, 1)
        _atomic_text(
            self.agents_path,
            before + f"{self.start}\n{content.strip()}\n{self.end}" + after,
        )

    def validate_content(self, content: str, category: str) -> None:
        if category not in ALLOWED_CATEGORIES:
            raise ValueError("category is outside the admitted Group tuning scope")
        stripped = content.strip()
        if not stripped or self.start in stripped or self.end in stripped:
            raise ValueError("candidate must contain one non-empty tuning body")
        if re.search(r"(?m)^#{1,2}\s", stripped):
            raise ValueError("top-level headings are not allowed in the tuning block")
        lowered = stripped.casefold()
        if any(re.search(pattern, lowered, re.IGNORECASE | re.DOTALL) for pattern in self._PROTECTED_PATTERNS):
            raise ValueError("candidate attempts to change a protected policy surface")

    def save_candidate(
        self,
        candidate_id: str,
        value: dict[str, Any],
        *,
        task_id: str = "",
        message_id: str = "",
        sender_id: str = "",
    ) -> dict[str, Any]:
        identifier = _identifier(candidate_id, "candidate_id")
        with self._exclusive():
            active = self._active_unlocked()
            record = {
                "preview": str(value.get("preview") or "").strip(),
                "based_on_version_id": str(value.get("based_on_version_id") or "").strip(),
                "based_on_content_identity": active["content_identity"],
                "category": str(value.get("category") or "").strip(),
                "content": str(value.get("content") or "").strip(),
                "sources": list(value.get("sources") or []),
                "status": "candidate",
            }
            if task_id:
                record["created"] = {
                    "task_id": task_id,
                    "message_id": message_id,
                    "sender_id": sender_id,
                    "accepted_at": float(value.get("accepted_at") or 0),
                }
            if not record["preview"] or not record["based_on_version_id"]:
                raise ValueError("preview and base version are required")
            if record["based_on_version_id"] != active["version_id"]:
                raise ValueError("candidate base version is not active")
            self.validate_content(record["content"], record["category"])
            return self._candidate_store.save(identifier, record)

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        return self._candidate_store.get(candidate_id)

    def confirm(self, candidate_id: str, *, task_id: str, message_id: str, sender_id: str, accepted_at: float, preview_delivered: bool) -> dict[str, Any]:
        with self._exclusive():
            def validate(record: dict[str, Any]) -> None:
                created = record.get("created", {})
                if created.get("task_id") == task_id or accepted_at <= float(created.get("accepted_at") or 0):
                    raise ValueError("confirmation requires a later accepted QQ message")
                if not preview_delivered:
                    raise ValueError("candidate preview was not confirmed delivered")

            return self._candidate_store.confirm(
                candidate_id,
                {"task_id": task_id, "message_id": message_id, "sender_id": sender_id, "accepted_at": accepted_at},
                validate=validate,
            )

    def publish(self, candidate_id: str, publication_id: str) -> tuple[int, dict[str, Any]]:
        publication_id = _identifier(publication_id, "publication_id")
        receipt_path = self._receipt_store.path(publication_id)
        with self._exclusive():
            record = self.get_candidate(candidate_id)
            if record is None:
                return 404, {"status": "unknown_candidate"}
            request = {"candidate_id": candidate_id, "content": record["content"]}
            if receipt_path.exists():
                prior = json.loads(receipt_path.read_text(encoding="utf-8"))
                if prior["request"] != request:
                    return 409, {"status": "publication_id_conflict"}
                return self._complete_pending(receipt_path, prior)
            blocked = self._recover_pending()
            if blocked is not None:
                return 503, blocked
            if record["status"] != "confirmed":
                return 409, {"status": "candidate_not_confirmed"}
            active = self._active_unlocked()
            if active["version_id"] != record["based_on_version_id"] or active["content_identity"] != record["based_on_content_identity"]:
                public_active = {
                    key: value
                    for key, value in active.items()
                    if key != "content_identity"
                }
                return 409, {"status": "base_version_changed", "active": public_active}
            self.validate_content(record["content"], record["category"])
            version = int(active["version"]) + 1
            version_id = f"v{version:06d}"
            _atomic_text(self.versions / f"{version_id}.md", record["content"] + "\n")
            result = {"status": "ok", "outcome": "confirmed", "publication_id": publication_id, "version": version, "version_id": version_id}
            journal = {
                "state": "pending",
                "request": request,
                "result": result,
                "base_version_id": active["version_id"],
                "base_content_identity": active["content_identity"],
                "next_state": {"version": version, "version_id": version_id, "content_identity": _content_identity(record["content"])},
            }
            self._receipt_store.save(publication_id, journal)
            return self._complete_pending(receipt_path, journal)

    def publication_result(self, publication_id: str) -> tuple[int, dict[str, Any]]:
        path = self._receipt_store.path(publication_id)
        if not path.exists():
            return 404, {"status": "unknown_publication"}
        with self._exclusive():
            return self._complete_pending(path, json.loads(path.read_text(encoding="utf-8")))

    def _complete_pending(self, path: Path, journal: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if journal.get("state") == "confirmed":
            return 200, journal["result"]
        next_state = journal["next_state"]
        version_path = self.versions / f"{next_state['version_id']}.md"
        if not version_path.exists():
            return 503, {"status": "publication_version_missing"}
        expected = version_path.read_text(encoding="utf-8").strip()
        current = json.loads((self.root / "active.json").read_text(encoding="utf-8"))
        if current["version_id"] == journal["base_version_id"]:
            if _content_identity(self._read_block()) != journal["base_content_identity"]:
                return 503, {"status": "publication_base_content_changed"}
            self._replace_block(expected)
            _atomic_json(self.root / "active.json", next_state)
            current = next_state
        if current != next_state or self._read_block() != expected:
            return 503, {"status": "publication_recovery_pending"}
        candidate_id = journal["request"]["candidate_id"]
        record = self.get_candidate(candidate_id)
        if record is None:
            return 503, {"status": "publication_candidate_missing"}
        self._candidate_store.mark_published(candidate_id, journal["result"])
        confirmed = {**journal, "state": "confirmed"}
        _atomic_json(path, confirmed)
        return 200, journal["result"]

    def _recover_pending(self) -> dict[str, Any] | None:
        for path, journal in self._receipt_store.pending():
            status, result = self._complete_pending(path, journal)
            if status != 200:
                return {"status": "publication_recovery_blocked", "recovery": result}
        return None
