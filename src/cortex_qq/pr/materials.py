from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any


MANIFEST_PATH = ".review/workflow.json"
INPUT_BLOCK = re.compile(
    r"```json review-inputs-v1\s*(\{.*?\})\s*```",
    re.DOTALL,
)


class MaterialAdmissionError(ValueError):
    """A trusted PR head does not carry an executable review workflow."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class WorkflowInput:
    role: str
    path: str
    content: str


@dataclass(frozen=True)
class AdmittedMaterials:
    taskbook_id: str
    taskbook_revision: str
    project: str
    route_id: str
    taskbook_path: str
    plan_review_path: str
    taskbook: str
    plan_review: str
    required_inputs: tuple[WorkflowInput, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return (
            MANIFEST_PATH,
            self.taskbook_path,
            self.plan_review_path,
            *(item.path for item in self.required_inputs),
        )


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MaterialAdmissionError("invalid_manifest", f"{field} must be an object")
    return value


def _text(value: Any, field: str) -> str:
    result = str(value or "").strip()
    if not result or any(character in result for character in "\r\n\0"):
        raise MaterialAdmissionError(
            "invalid_manifest", f"{field} must be one non-empty line"
        )
    return result


def _safe_path(value: Any, field: str) -> str:
    text = _text(value, field)
    path = PurePosixPath(text)
    if (
        path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise MaterialAdmissionError(
            "unsafe_path", f"{field} must stay repository-relative"
        )
    if "\\" in text:
        raise MaterialAdmissionError(
            "unsafe_path", f"{field} must use POSIX separators"
        )
    return path.as_posix()


def _regular_file(root: Path, relative: str) -> Path:
    root = root.resolve(strict=True)
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as exc:
            raise MaterialAdmissionError("missing_file", relative) from exc
        if stat.S_ISLNK(mode):
            raise MaterialAdmissionError("symlink_file", relative)
    if not stat.S_ISREG(mode):
        raise MaterialAdmissionError("not_regular_file", relative)
    try:
        current.resolve(strict=True).relative_to(root)
    except ValueError as exc:
        raise MaterialAdmissionError("unsafe_path", relative) from exc
    return current


def _read_text(root: Path, relative: str) -> str:
    try:
        return _regular_file(root, relative).read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise MaterialAdmissionError("non_utf8_file", relative) from exc


def _read_json(root: Path, relative: str) -> dict[str, Any]:
    try:
        value = json.loads(_read_text(root, relative))
    except json.JSONDecodeError as exc:
        raise MaterialAdmissionError("invalid_json", relative) from exc
    return _object(value, relative)


def _input_rows(value: Any, *, field: str) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise MaterialAdmissionError("invalid_manifest", f"{field} must be a list")
    rows: list[dict[str, str]] = []
    roles: set[str] = set()
    paths: set[str] = set()
    for index, raw in enumerate(value):
        row = _object(raw, f"{field}[{index}]")
        if set(row) != {"role", "path"}:
            raise MaterialAdmissionError(
                "invalid_manifest", f"{field}[{index}] must contain only role and path"
            )
        role = _text(row.get("role"), f"{field}[{index}].role")
        path = _safe_path(row.get("path"), f"{field}[{index}].path")
        if role in roles:
            raise MaterialAdmissionError("duplicate_role", role)
        if path in paths:
            raise MaterialAdmissionError("duplicate_path", path)
        roles.add(role)
        paths.add(path)
        rows.append({"role": role, "path": path})
    return rows


def _taskbook_declared_inputs(taskbook: str) -> list[dict[str, str]]:
    blocks = INPUT_BLOCK.findall(taskbook)
    if len(blocks) != 1:
        raise MaterialAdmissionError(
            "missing_input_projection",
            "taskbook must contain exactly one json review-inputs-v1 block",
        )
    try:
        projection = json.loads(blocks[0])
    except json.JSONDecodeError as exc:
        raise MaterialAdmissionError("invalid_input_projection", str(exc)) from exc
    projection = _object(projection, "review-inputs-v1")
    if set(projection) != {"schema_version", "required_inputs"}:
        raise MaterialAdmissionError(
            "invalid_input_projection", "projection fields do not match schema v1"
        )
    if projection.get("schema_version") != 1:
        raise MaterialAdmissionError("unsupported_schema", "input projection")
    return _input_rows(projection.get("required_inputs"), field="required_inputs")


def _require_semantic_preflight(
    *,
    taskbook: str,
    review: str,
    taskbook_id: str,
    revision: str,
    project: str,
    route_id: str,
    input_roles: set[str],
) -> None:
    opening = "\n".join(taskbook.splitlines()[:35]).upper()
    if "PERMANENTLY INVALIDATED" in opening or "DO NOT EXECUTE" in opening:
        raise MaterialAdmissionError("invalidated_taskbook", taskbook_id)
    if f"Taskbook ID: `{taskbook_id}`" not in taskbook:
        raise MaterialAdmissionError("taskbook_mismatch", "taskbook_id")
    if f"Revision: `{revision}`" not in taskbook:
        raise MaterialAdmissionError("taskbook_mismatch", "revision")
    if project not in taskbook:
        raise MaterialAdmissionError("project_mismatch", project)
    if route_id not in taskbook:
        raise MaterialAdmissionError("route_mismatch", route_id)
    confirmation_markers = (
        "User Confirmation",
        "User response",
        "Execution eligibility after this event: eligible",
    )
    if not all(marker in taskbook for marker in confirmation_markers):
        raise MaterialAdmissionError("unconfirmed_taskbook", taskbook_id)
    assigned = (
        "### Direct Execution" in taskbook
        or "### Handoff" in taskbook
        or "Direct Execution Assignment" in taskbook
    )
    if (
        not assigned
        or route_id not in taskbook[taskbook.find("Execution Assignment") :]
    ):
        raise MaterialAdmissionError("unassigned_taskbook", route_id)
    if "- Overall: `pass`" not in review:
        raise MaterialAdmissionError("review_not_passed", revision)
    reviewed_revision = re.search(r"- Reviewed revision:\s*(.+)", review)
    if reviewed_revision is None or revision not in reviewed_revision.group(1):
        raise MaterialAdmissionError("review_mismatch", revision)
    if taskbook_id not in review:
        raise MaterialAdmissionError("review_mismatch", taskbook_id)
    if "focused successor" in review.lower():
        required = {"predecessor_taskbook", "predecessor_plan_review"}
        if not required.issubset(input_roles):
            raise MaterialAdmissionError(
                "incomplete_successor", "focused successor lacks predecessor inputs"
            )


def admit_materials(
    checkout: str | Path, *, expected_project: str
) -> AdmittedMaterials:
    """Admit one exact-head, by-value review workflow closure."""

    root = Path(checkout).resolve(strict=True)
    manifest = _read_json(root, MANIFEST_PATH)
    expected_keys = {
        "schema_version",
        "taskbook_id",
        "taskbook_revision",
        "project",
        "route_id",
        "taskbook",
        "plan_review",
        "required_inputs",
    }
    if set(manifest) != expected_keys:
        raise MaterialAdmissionError(
            "invalid_manifest", "workflow manifest fields do not match schema v1"
        )
    if manifest.get("schema_version") != 1:
        raise MaterialAdmissionError("unsupported_schema", MANIFEST_PATH)
    taskbook_id = _text(manifest.get("taskbook_id"), "taskbook_id")
    revision = _text(manifest.get("taskbook_revision"), "taskbook_revision")
    project = _text(manifest.get("project"), "project")
    if project != expected_project:
        raise MaterialAdmissionError("project_mismatch", project)
    route_id = _text(manifest.get("route_id"), "route_id")
    taskbook_path = _safe_path(manifest.get("taskbook"), "taskbook")
    review_path = _safe_path(manifest.get("plan_review"), "plan_review")
    rows = _input_rows(manifest.get("required_inputs"), field="required_inputs")
    all_paths = [taskbook_path, review_path, *(row["path"] for row in rows)]
    if len(all_paths) != len(set(all_paths)) or MANIFEST_PATH in all_paths:
        raise MaterialAdmissionError("duplicate_path", "workflow closure")
    taskbook = _read_text(root, taskbook_path)
    review = _read_text(root, review_path)
    declared = _taskbook_declared_inputs(taskbook)
    if rows != declared:
        raise MaterialAdmissionError(
            "input_projection_mismatch", "manifest and taskbook required_inputs differ"
        )
    inputs = tuple(
        WorkflowInput(row["role"], row["path"], _read_text(root, row["path"]))
        for row in rows
    )
    _require_semantic_preflight(
        taskbook=taskbook,
        review=review,
        taskbook_id=taskbook_id,
        revision=revision,
        project=project,
        route_id=route_id,
        input_roles={item.role for item in inputs},
    )
    return AdmittedMaterials(
        taskbook_id=taskbook_id,
        taskbook_revision=revision,
        project=project,
        route_id=route_id,
        taskbook_path=taskbook_path,
        plan_review_path=review_path,
        taskbook=taskbook,
        plan_review=review,
        required_inputs=inputs,
    )
