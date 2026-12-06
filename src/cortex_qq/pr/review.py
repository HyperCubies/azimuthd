from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Literal, Protocol

from cortex_qq.pr.ci import CIRun
from cortex_qq.pr.github import run_command
from cortex_qq.pr.materials import AdmittedMaterials


REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "outcome",
        "summary",
        "items",
        "repair_instructions",
        "decision_question",
        "decision_options",
    ],
    "properties": {
        "outcome": {
            "type": "string",
            "enum": ["pass", "repair", "decision", "blocked"],
        },
        "summary": {"type": "string", "minLength": 1},
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item_id", "status", "evidence", "finding"],
                "properties": {
                    "item_id": {"type": "string", "minLength": 1},
                    "status": {
                        "type": "string",
                        "enum": ["pass", "fail", "not_applicable"],
                    },
                    "evidence": {"type": "string", "minLength": 1},
                    "finding": {"type": "string"},
                },
            },
        },
        "repair_instructions": {"type": "string"},
        "decision_question": {"type": "string"},
        "decision_options": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
    },
}


class ReviewError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReviewItem:
    item_id: str
    status: Literal["pass", "fail", "not_applicable"]
    evidence: str
    finding: str = ""


@dataclass(frozen=True)
class ReviewResult:
    outcome: Literal["pass", "repair", "decision", "blocked"]
    summary: str
    items: tuple[ReviewItem, ...]
    repair_instructions: str = ""
    decision_question: str = ""
    decision_options: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value: Any) -> "ReviewResult":
        if not isinstance(value, dict):
            raise ReviewError("review output must be an object")
        outcome = str(value.get("outcome") or "")
        if outcome not in {"pass", "repair", "decision", "blocked"}:
            raise ReviewError("review outcome is invalid")
        summary = str(value.get("summary") or "").strip()
        raw_items = value.get("items")
        if not summary or not isinstance(raw_items, list) or not raw_items:
            raise ReviewError("review summary and item map are required")
        items: list[ReviewItem] = []
        seen: set[str] = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ReviewError("review item must be an object")
            item_id = str(raw.get("item_id") or "").strip()
            status = str(raw.get("status") or "")
            evidence = str(raw.get("evidence") or "").strip()
            if (
                not item_id
                or item_id in seen
                or status not in {"pass", "fail", "not_applicable"}
                or not evidence
            ):
                raise ReviewError("review item is incomplete, duplicate, or invalid")
            seen.add(item_id)
            items.append(
                ReviewItem(
                    item_id, status, evidence, str(raw.get("finding") or "").strip()
                )
            )
        repairs = str(value.get("repair_instructions") or "").strip()
        question = str(value.get("decision_question") or "").strip()
        raw_options = value.get("decision_options") or []
        if not isinstance(raw_options, list):
            raise ReviewError("decision_options must be a list")
        options = tuple(str(item).strip() for item in raw_options if str(item).strip())
        if outcome == "pass" and any(item.status == "fail" for item in items):
            raise ReviewError("pass outcome contains failed items")
        if outcome == "repair" and not repairs:
            raise ReviewError("repair outcome requires repair_instructions")
        if outcome == "decision" and (not question or len(options) < 2):
            raise ReviewError(
                "decision outcome requires a question and at least two options"
            )
        return cls(outcome, summary, tuple(items), repairs, question, options)

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "summary": self.summary,
            "items": [item.__dict__ for item in self.items],
            "repair_instructions": self.repair_instructions,
            "decision_question": self.decision_question,
            "decision_options": list(self.decision_options),
        }


class Reviewer(Protocol):
    def review(
        self,
        checkout: Path,
        materials: AdmittedMaterials,
        ci: CIRun,
        *,
        decision: str | None = None,
    ) -> ReviewResult:
        ...

    def repair(
        self,
        checkout: Path,
        materials: AdmittedMaterials,
        review: ReviewResult,
        ci: CIRun,
    ) -> None:
        ...


class CodexReviewer:
    def __init__(
        self,
        executable: str | Path,
        *,
        timeout_seconds: int,
        review_skill: str | Path | None = None,
    ):
        self.executable = str(executable)
        self.timeout_seconds = timeout_seconds
        self.review_skill = (
            str(Path(review_skill)) if review_skill is not None else ""
        )

    def _run(
        self, argv: list[str], *, checkout: Path, prompt: str
    ) -> subprocess.CompletedProcess[str]:
        return run_command(
            argv,
            cwd=checkout,
            timeout=self.timeout_seconds,
            input_text=prompt,
            error_cls=ReviewError,
            fail_prefix="Codex invocation failed",
            exit_prefix="Codex",
            run_fn=subprocess.run,
        )

    def review(
        self,
        checkout: Path,
        materials: AdmittedMaterials,
        ci: CIRun,
        *,
        decision: str | None = None,
    ) -> ReviewResult:
        with tempfile.TemporaryDirectory(prefix="reviewer-pr-review-") as temporary:
            schema = Path(temporary) / "schema.json"
            output = Path(temporary) / "result.json"
            schema.write_text(json.dumps(REVIEW_SCHEMA), encoding="utf-8")
            prompt = (
                "Act as the PR Controller reviewer for this trusted internal exact Git head. "
                + (
                    f"Read the complete repository review skill at {self.review_skill} first. "
                    if self.review_skill and Path(self.review_skill).is_file()
                    else ""
                )
                + "Read .review/workflow.json and every named workflow file. Inspect "
                "the actual diff and CI evidence against every "
                "applicable taskbook acceptance item. Return pass only with item-by-item evidence. "
                "Use repair for deterministic code/document defects. Use decision only for a truly "
                "non-unique semantic or authority choice; mechanical Git overlap is repair work. "
                "Use blocked only for a prerequisite no repository edit can resolve.\n\n"
                f"Taskbook: {materials.taskbook_id}/{materials.taskbook_revision}\n"
                f"Route: {materials.route_id}\n"
                f"Correlated user decision: {decision or '<none>'}\n"
                f"CI: {json.dumps(ci.summary(), ensure_ascii=False)}"
            )
            self._run(
                [
                    self.executable,
                    "exec",
                    "--ephemeral",
                    "--sandbox",
                    "read-only",
                    "--output-schema",
                    str(schema),
                    "-o",
                    str(output),
                    "-C",
                    str(checkout),
                    "-",
                ],
                checkout=checkout,
                prompt=prompt,
            )
            try:
                raw = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ReviewError(f"cannot read structured review: {exc}") from exc
        return ReviewResult.from_dict(raw)

    def repair(
        self,
        checkout: Path,
        materials: AdmittedMaterials,
        review: ReviewResult,
        ci: CIRun,
    ) -> None:
        prompt = (
            "Repair this trusted internal PR in place. Stay inside the confirmed taskbook and do "
            + (
                f"Read the complete repository review skill at {self.review_skill} first. "
                if self.review_skill and Path(self.review_skill).is_file()
                else ""
            )
            + "not change workflow authority, deploy, restart services, create PRs, commit, push, or merge. "
            "Resolve every deterministic review/CI defect, preserve unrelated work, and leave the "
            "working tree ready for the Controller to rerun all checks.\n\n"
            f"Taskbook: {materials.taskbook_id}/{materials.taskbook_revision}\n"
            f"Review: {json.dumps(review.as_dict(), ensure_ascii=False)}\n"
            f"CI: {json.dumps(ci.summary(), ensure_ascii=False)}"
        )
        self._run(
            [
                self.executable,
                "exec",
                "--ephemeral",
                "--sandbox",
                "workspace-write",
                "-C",
                str(checkout),
                "-",
            ],
            checkout=checkout,
            prompt=prompt,
        )
