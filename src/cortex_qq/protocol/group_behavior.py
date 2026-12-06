from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from cortex_qq.protocol.behavior_tuning_core import ExactCandidateStore, InterprocessLock, PublicationJournalStore, atomic_json as _atomic_json, atomic_text as _atomic_text, safe_identifier as _safe_identifier


from cortex.paths import setting


class GroupBehaviorStore:
    """Single-writer immutable GROUP behavior snapshots with idempotent receipts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.snapshots = root / "snapshots"
        self.receipts = root / "receipts"
        self._journals = PublicationJournalStore(self.receipts)
        self._lock = InterprocessLock(root / setting("CORTEX_GROUP_BEHAVIOR_LOCK", ".group-behavior.lock"))
        root.mkdir(parents=True, exist_ok=True)
        self.snapshots.mkdir(exist_ok=True)
        self.receipts.mkdir(exist_ok=True)
        if not (root / "active.json").exists():
            _atomic_text(self.snapshots / "v000000.md", "")
            _atomic_json(
                root / "active.json",
                {"version": 0, "snapshot_id": "v000000", "adjustments": {}},
            )
        self._recover_pending_publications()

    def active(self, *, include_markdown: bool = True) -> dict[str, Any]:
        state = json.loads((self.root / "active.json").read_text(encoding="utf-8"))
        state.setdefault("adjustments", {})
        if include_markdown:
            state["markdown"] = (self.snapshots / f"{state['snapshot_id']}.md").read_text(
                encoding="utf-8"
            )
        return state

    def pin_inbound(self, inbound: dict[str, Any]) -> dict[str, Any]:
        """Attach the exact active snapshot to one accepted inbound payload."""
        metadata = inbound.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            inbound["metadata"] = metadata
        pinned = self.active()
        metadata["group_behavior"] = pinned
        return pinned

    def publish(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            publication_id = _safe_identifier(
                str(request.get("publication_id") or ""), "publication_id"
            )
        except ValueError as exc:
            return 422, {"status": "invalid_publication", "error": str(exc)}
        based_on = str(request.get("based_on_snapshot_id") or "").strip()
        try:
            adjustment_id = _safe_identifier(
                str(request.get("adjustment_id") or ""), "adjustment_id"
            )
        except ValueError as exc:
            return 422, {"status": "invalid_publication", "error": str(exc)}
        operation = str(request.get("operation") or "").strip()
        adjustment_markdown = str(request.get("adjustment_markdown") or "")
        if (
            not publication_id
            or not based_on
            or operation not in {"add", "replace", "remove"}
            or (operation != "remove" and not adjustment_markdown.strip())
        ):
            return 422, {"status": "invalid_publication"}
        payload = {
            "publication_id": publication_id,
            "based_on_snapshot_id": based_on,
            "adjustment_id": adjustment_id,
            "operation": operation,
            "adjustment_markdown": adjustment_markdown,
            "preview": str(request.get("preview") or ""),
            "sources": list(request.get("sources") or []),
        }
        receipt_path = self.receipts / f"{publication_id}.json"
        with self._lock.hold():
            if receipt_path.exists():
                prior = json.loads(receipt_path.read_text(encoding="utf-8"))
                if prior.get("request") != payload:
                    return 409, {"status": "publication_id_conflict"}
                return self._complete_pending(receipt_path, prior)
            blocked = self._recover_pending_publications(exclude=publication_id)
            if blocked is not None:
                return 503, blocked
            current = self.active(include_markdown=False)
            if current["snapshot_id"] != based_on:
                return 409, {"status": "base_snapshot_changed", "active": current}
            adjustments = dict(current.get("adjustments") or {})
            if operation == "add" and adjustment_id in adjustments:
                return 409, {"status": "adjustment_already_exists"}
            if operation in {"replace", "remove"} and adjustment_id not in adjustments:
                return 409, {"status": "unknown_adjustment"}
            if operation == "remove":
                del adjustments[adjustment_id]
            else:
                adjustments[adjustment_id] = adjustment_markdown
            markdown = self.compile(adjustments)
            version = int(current["version"]) + 1
            snapshot_id = f"v{version:06d}"
            snapshot_path = self.snapshots / f"{snapshot_id}.md"
            _atomic_text(snapshot_path, markdown)
            result = {
                "status": "ok",
                "outcome": "confirmed",
                "publication_id": publication_id,
                "snapshot_id": snapshot_id,
                "version": version,
            }
            next_state = {
                "version": version,
                "snapshot_id": snapshot_id,
                "adjustments": adjustments,
            }
            journal = {
                "state": "pending",
                "request": payload,
                "result": result,
                "base_snapshot_id": based_on,
                "next_state": next_state,
            }
            _atomic_json(receipt_path, journal)
            return self._complete_pending(receipt_path, journal)

    @staticmethod
    def compile(adjustments: dict[str, str]) -> str:
        if not adjustments:
            return ""
        sections = ["# GROUP Published Behavior"]
        for adjustment_id, markdown in adjustments.items():
            sections.extend(["", f"## {adjustment_id}", markdown.strip()])
        return "\n".join(sections).rstrip() + "\n"

    def _complete_pending(
        self, receipt_path: Path, journal: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if journal.get("state") == "confirmed":
            return 200, journal["result"]
        current = self.active(include_markdown=False)
        next_state = dict(journal["next_state"])
        snapshot_path = self.snapshots / f"{next_state['snapshot_id']}.md"
        expected_markdown = self.compile(dict(next_state.get("adjustments") or {}))
        if (
            not snapshot_path.exists()
            or snapshot_path.read_text(encoding="utf-8") != expected_markdown
        ):
            return 503, {"status": "publication_snapshot_mismatch"}
        if current["snapshot_id"] == journal["base_snapshot_id"]:
            _atomic_json(self.root / "active.json", next_state)
            current = next_state
        applied = current == next_state
        if not applied:
            return 503, {"status": "publication_recovery_pending"}
        confirmed = {**journal, "state": "confirmed"}
        _atomic_json(receipt_path, confirmed)
        return 200, journal["result"]

    def _recover_pending_publications(
        self, *, exclude: str = ""
    ) -> dict[str, Any] | None:
        """Serialize recovery before a later publication may reuse a version."""
        for path, journal in self._journals.pending():
            publication_id = str(journal.get("request", {}).get("publication_id") or "")
            if publication_id == exclude:
                continue
            status, result = self._complete_pending(path, journal)
            if status != 200:
                return {
                    "status": "publication_recovery_blocked",
                    "publication_id": publication_id,
                    "recovery": result,
                }
        return None

    def publication_result(self, publication_id: str) -> tuple[int, dict[str, Any]]:
        try:
            identifier = _safe_identifier(publication_id, "publication_id")
        except ValueError as exc:
            return 422, {"status": "invalid_publication", "error": str(exc)}
        path = self._journals.path(identifier)
        with self._lock.hold():
            if not path.exists():
                return 404, {"status": "unknown_publication"}
            return self._complete_pending(
                path, json.loads(path.read_text(encoding="utf-8"))
            )


class GroupCandidateStore:
    """Backstage-owned exact preview/candidate records."""

    def __init__(self, root: Path) -> None:
        self.root = root / "candidates"
        self._records = ExactCandidateStore(self.root)

    def save(self, candidate_id: str, value: dict[str, Any]) -> dict[str, Any]:
        identifier = _safe_identifier(candidate_id, "candidate_id")
        record = {
            "preview": str(value.get("preview") or ""),
            "based_on_snapshot_id": str(value.get("based_on_snapshot_id") or ""),
            "adjustment_id": _safe_identifier(
                str(value.get("adjustment_id") or ""), "adjustment_id"
            ),
            "operation": str(value.get("operation") or ""),
            "adjustment_markdown": str(value.get("adjustment_markdown") or ""),
            "sources": list(value.get("sources") or []),
            "status": "candidate",
        }
        if (
            not record["preview"].strip()
            or not record["based_on_snapshot_id"]
            or record["operation"] not in {"add", "replace", "remove"}
            or (
                record["operation"] != "remove"
                and not record["adjustment_markdown"].strip()
            )
        ):
            raise ValueError("preview, base snapshot and a valid local adjustment are required")
        return self._records.save(identifier, record)

    def get(self, candidate_id: str) -> dict[str, Any] | None:
        return self._records.get(candidate_id)

    def mark_published(self, candidate_id: str, result: dict[str, Any]) -> None:
        self._records.mark_published(candidate_id, result)

    def confirm(
        self, candidate_id: str, *, task_id: str, message_id: str, sender_id: str
    ) -> dict[str, Any]:
        return self._records.confirm(
            candidate_id,
            {"task_id": task_id, "message_id": message_id, "sender_id": sender_id},
        )


class GroupPublicationClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    async def state(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(f"{self.base_url}/internal/group/behavior")
        response.raise_for_status()
        return response.json()

    async def publish(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(f"{self.base_url}/internal/group/behavior/publish", json=body)
        try:
            payload = response.json()
        except ValueError:
            payload = {"status": "unknown", "error_kind": "invalid_response"}
        return response.status_code, payload

    async def result(self, publication_id: str) -> tuple[int, dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.base_url}/internal/group/behavior/publications/{publication_id}"
            )
        return response.status_code, response.json()


class GroupMemoryReader:
    """Narrow read-only projection retaining paths and existing status text."""

    ALLOWED_ROOTS = frozenset({"daily", "materials", "profiles", "review"})

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def read(self, relative_path: str) -> dict[str, str]:
        candidate = (self.root / relative_path).resolve()
        if self.root not in candidate.parents or candidate.suffix != ".md":
            raise ValueError("memory path is outside the GROUP memory root")
        relative = candidate.relative_to(self.root)
        if not relative.parts or relative.parts[0] not in self.ALLOWED_ROOTS:
            raise ValueError("memory layer is not exposed")
        return {"path": relative.as_posix(), "content": candidate.read_text(encoding="utf-8")}

    def query(self, query: str = "", *, qq_id: str = "", topic: str = "", limit: int = 20) -> list[dict[str, str]]:
        needle = query.casefold().strip()
        matches: list[dict[str, str]] = []
        for path in sorted(self.root.rglob("*.md")):
            relative = path.relative_to(self.root)
            if not relative.parts or relative.parts[0] not in self.ALLOWED_ROOTS:
                continue
            relative_text = relative.as_posix()
            if qq_id and qq_id not in relative_text:
                continue
            if topic and topic.casefold() not in relative_text.casefold():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if needle and needle not in text.casefold() and needle not in relative_text.casefold():
                continue
            matches.append({"path": relative_text, "content": text[:8000]})
            if len(matches) >= limit:
                break
        return matches
