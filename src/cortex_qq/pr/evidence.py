"""Deterministic trusted-PR evidence policy and task binding selection."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path, PurePosixPath
from typing import Any
import re
import sys


RUNTIME_CLASSES = {"pure_python", "filesystem", "process", "network", "github", "qq"}
PLATFORMS = {"linux", "darwin", "windows"}
OUTCOMES = {"pass", "fail", "skipped"}
REVIEW_OUTCOMES = {"pass", "fail", "not_performed"}
REVIEWER_KINDS = {"internal_controller", "independent_agent", "human"}
SEVERITIES = {"info", "warning", "blocking"}


class EvidencePolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Selection:
    checks: tuple[str, ...]
    review_dimensions: tuple[str, ...]
    full: bool
    reasons: tuple[str, ...]


def _object(value: Any, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise EvidencePolicyError(f"{name} must contain exactly {sorted(fields)}")
    return value


def _strings(value: Any, name: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise EvidencePolicyError(f"{name} must be a{' non-empty' if nonempty else ''} list")
    if any(not isinstance(item, str) or not item for item in value) or len(set(value)) != len(value):
        raise EvidencePolicyError(f"{name} must contain unique non-empty strings")
    return value


def _path(value: str, name: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or value.startswith("./"):
        raise EvidencePolicyError(f"{name} must be repository-relative")
    return value


def load_policy(path: Path) -> dict[str, Any]:
    raw = _object(json.loads(path.read_text()), {
        "schema_version", "checks", "path_rules", "dependency_paths", "broad_risk_paths"
    }, "policy")
    if raw["schema_version"] != 1:
        raise EvidencePolicyError("unsupported policy schema")
    checks = raw["checks"]
    if not isinstance(checks, list) or not checks:
        raise EvidencePolicyError("checks must be non-empty")
    ids: set[str] = set()
    for index, item in enumerate(checks):
        item = _object(item, {"id", "commands", "runtime_classes", "platforms"}, f"check {index}")
        check_id = item["id"]
        if not isinstance(check_id, str) or not check_id or check_id in ids:
            raise EvidencePolicyError("check ids must be unique non-empty strings")
        ids.add(check_id)
        commands = item["commands"]
        if not isinstance(commands, list) or not commands:
            raise EvidencePolicyError("commands must be non-empty")
        for command in commands:
            _strings(command, "command", nonempty=True)
        runtime = set(_strings(item["runtime_classes"], "runtime_classes"))
        platforms = set(_strings(item["platforms"], "platforms", nonempty=True))
        if not runtime <= RUNTIME_CLASSES or not platforms <= PLATFORMS:
            raise EvidencePolicyError("unknown runtime class or platform")
    rules = raw["path_rules"]
    if not isinstance(rules, list) or not rules:
        raise EvidencePolicyError("path_rules must be non-empty")
    for index, rule in enumerate(rules):
        rule = _object(rule, {"glob", "check_ids", "coupling"}, f"path rule {index}")
        _path(rule["glob"], "rule glob")
        refs = set(_strings(rule["check_ids"], "check_ids"))
        if not refs <= ids or rule["coupling"] not in {"bounded", "broad"}:
            raise EvidencePolicyError("invalid path rule")
    for field in ("dependency_paths", "broad_risk_paths"):
        for value in _strings(raw[field], field):
            _path(value, field)
    return raw


def load_binding(path: Path, policy: dict[str, Any]) -> dict[str, Any]:
    raw = _object(json.loads(path.read_text()), {
        "schema_version", "taskbook", "acceptance", "workflow_gates", "review_dimensions"
    }, "binding")
    if raw["schema_version"] != 1:
        raise EvidencePolicyError("unsupported binding schema")
    _object(raw["taskbook"], {"id", "revision"}, "taskbook")
    check_ids = {item["id"] for item in policy["checks"]}
    dimensions: set[str] = set()
    for item in raw["review_dimensions"]:
        item = _object(item, {"id", "path_globs"}, "review dimension")
        if item["id"] in dimensions or not item["id"]:
            raise EvidencePolicyError("duplicate review dimension")
        dimensions.add(item["id"])
        for glob in _strings(item["path_globs"], "path_globs", nonempty=True):
            _path(glob, "dimension glob")
    accepted: set[str] = set()
    for item in raw["acceptance"]:
        item = _object(item, {"id", "check_ids", "review_dimension_ids"}, "acceptance")
        if item["id"] in accepted or not item["id"]:
            raise EvidencePolicyError("duplicate acceptance id")
        accepted.add(item["id"])
        if not set(_strings(item["check_ids"], "acceptance checks", nonempty=True)) <= check_ids:
            raise EvidencePolicyError("unknown acceptance check")
        if not set(_strings(item["review_dimension_ids"], "acceptance dimensions", nonempty=True)) <= dimensions:
            raise EvidencePolicyError("unknown acceptance dimension")
    gates: set[str] = set()
    for item in raw["workflow_gates"]:
        item = _object(item, {"id", "kind"}, "workflow gate")
        if item["id"] in accepted | gates or item["kind"] not in {
            "independent_final_review", "external_runtime", "deployment", "permission"
        }:
            raise EvidencePolicyError("invalid workflow gate")
        gates.add(item["id"])
    return raw


def _oid(value: Any, name: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40,64}", value) is None:
        raise EvidencePolicyError(f"{name} must be a full Git object id")
    return value


def load_receipt(path: Path, policy: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
    raw = _object(json.loads(path.read_text()), {
        "schema_version", "tested_head", "base_head", "taskbook", "policy_blob",
        "binding_blob", "taskbook_blob", "environment", "checks", "review", "residuals"
    }, "receipt")
    if raw["schema_version"] != 1:
        raise EvidencePolicyError("unsupported receipt schema")
    _oid(raw["tested_head"], "tested_head")
    _oid(raw["base_head"], "base_head")
    _oid(raw["policy_blob"], "policy_blob")
    _oid(raw["binding_blob"], "binding_blob")
    _oid(raw["taskbook_blob"], "taskbook_blob")
    taskbook = _object(raw["taskbook"], {"id", "revision"}, "receipt taskbook")
    if taskbook != binding["taskbook"]:
        raise EvidencePolicyError("receipt taskbook does not match binding")
    environment = _object(raw["environment"], {"python", "platform", "dependency_blobs"}, "environment")
    if not isinstance(environment["python"], str) or re.fullmatch(r"\d+\.\d+", environment["python"]) is None:
        raise EvidencePolicyError("python must be major.minor")
    if environment["platform"] not in PLATFORMS:
        raise EvidencePolicyError("unknown platform")
    if not isinstance(environment["dependency_blobs"], dict):
        raise EvidencePolicyError("dependency_blobs must be an object")
    if set(environment["dependency_blobs"]) != set(policy["dependency_paths"]):
        raise EvidencePolicyError("dependency blob keys must match policy")
    for name, value in environment["dependency_blobs"].items():
        _oid(value, f"dependency blob {name}")
    expected = {item["id"]: item for item in policy["checks"]}
    seen: set[str] = set()
    if not isinstance(raw["checks"], list):
        raise EvidencePolicyError("receipt checks must be a list")
    for result in raw["checks"]:
        result = _object(result, {"id", "commands", "outcome"}, "check result")
        check_id = result["id"]
        if check_id not in expected or check_id in seen:
            raise EvidencePolicyError("unknown or duplicate receipt check")
        seen.add(check_id)
        if result["commands"] != expected[check_id]["commands"] or result["outcome"] not in OUTCOMES:
            raise EvidencePolicyError("receipt check differs from policy")
    if seen != set(expected):
        raise EvidencePolicyError("receipt must contain every policy check once")
    review = _object(raw["review"], {"outcome", "reviewer_kind", "dimension_ids"}, "review")
    dimensions = {item["id"] for item in binding["review_dimensions"]}
    if review["outcome"] not in REVIEW_OUTCOMES or review["reviewer_kind"] not in REVIEWER_KINDS:
        raise EvidencePolicyError("invalid review outcome or reviewer kind")
    if not set(_strings(review["dimension_ids"], "review dimensions")) <= dimensions:
        raise EvidencePolicyError("unknown receipt review dimension")
    residual_ids: set[str] = set()
    if not isinstance(raw["residuals"], list):
        raise EvidencePolicyError("residuals must be a list")
    for residual in raw["residuals"]:
        residual = _object(residual, {"id", "severity", "check_ids", "dimension_ids", "summary"}, "residual")
        if not isinstance(residual["id"], str) or not residual["id"] or residual["id"] in residual_ids:
            raise EvidencePolicyError("invalid residual id")
        residual_ids.add(residual["id"])
        if residual["severity"] not in SEVERITIES or not isinstance(residual["summary"], str) or not residual["summary"]:
            raise EvidencePolicyError("invalid residual")
        if not set(_strings(residual["check_ids"], "residual checks")) <= set(expected):
            raise EvidencePolicyError("unknown residual check")
        if not set(_strings(residual["dimension_ids"], "residual dimensions")) <= dimensions:
            raise EvidencePolicyError("unknown residual dimension")
    return raw


def receipt_coverage(receipt: dict[str, Any], policy: dict[str, Any], binding: dict[str, Any]) -> tuple[set[str], set[str]]:
    checks = {item["id"] for item in receipt["checks"] if item["outcome"] == "pass"}
    dimensions = (set(receipt["review"]["dimension_ids"])
                  if receipt["review"]["outcome"] == "pass" else set())
    all_checks = {item["id"] for item in policy["checks"]}
    all_dimensions = {item["id"] for item in binding["review_dimensions"]}
    for residual in receipt["residuals"]:
        if residual["severity"] != "blocking":
            continue
        if not residual["check_ids"] and not residual["dimension_ids"]:
            checks -= all_checks
            dimensions -= all_dimensions
        else:
            checks -= set(residual["check_ids"])
            dimensions -= set(residual["dimension_ids"])
    return checks, dimensions


def _matches(path: str, pattern: str) -> bool:
    return fnmatchcase(path, pattern) or PurePosixPath(path).match(pattern)


def select_paths(policy: dict[str, Any], binding: dict[str, Any], paths: list[str]) -> Selection:
    checks: set[str] = set()
    dimensions: set[str] = set()
    reasons: list[str] = []
    all_checks = {item["id"] for item in policy["checks"]}
    all_dimensions = {item["id"] for item in binding["review_dimensions"]}
    full = False
    for raw_path in paths:
        path = _path(raw_path, "changed path")
        if any(_matches(path, glob) for glob in policy["dependency_paths"]):
            full, reasons = True, [*reasons, f"dependency:{path}"]
            continue
        if any(_matches(path, glob) for glob in policy["broad_risk_paths"]):
            full, reasons = True, [*reasons, f"broad-risk:{path}"]
            continue
        rule = next((item for item in policy["path_rules"] if _matches(path, item["glob"])), None)
        if rule is None or rule["coupling"] == "broad":
            full, reasons = True, [*reasons, f"{'unknown' if rule is None else 'broad'}:{path}"]
            continue
        checks.update(rule["check_ids"])
        matched = {item["id"] for item in binding["review_dimensions"]
                   if any(_matches(path, glob) for glob in item["path_globs"])}
        if not matched:
            full, reasons = True, [*reasons, f"unmapped-review:{path}"]
        else:
            dimensions.update(matched)
            reasons.append(f"bounded:{path}")
    if full:
        checks, dimensions = all_checks, all_dimensions
    return Selection(tuple(sorted(checks)), tuple(sorted(dimensions)), full, tuple(reasons))


def _git(runner: Any, checkout: Path, *argv: str, allow_failure: bool = False) -> str:
    result = runner(["git", *argv], cwd=checkout)
    if getattr(result, "returncode", 0) and not allow_failure:
        raise EvidencePolicyError(f"git operation failed: {argv[0]}")
    return str(getattr(result, "stdout", "")).strip()


def evaluate_checkout(
    checkout: Path,
    *,
    current_head: str,
    current_base: str,
    runner: Any,
    repair_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate a carried receipt as an optional source of inheritance hints.

    An unusable receipt proves no result, but does not select replacement work.
    The integrator checks actual task evidence and integration effects.
    """
    reasons: list[str] = []
    try:
        policy = load_policy(checkout / ".review/pr-evidence-policy.json")
        binding = load_binding(checkout / ".review/pr-evidence-binding.json", policy)
        receipt = load_receipt(checkout / ".review/developer-evidence.json", policy, binding)
        workflow = json.loads((checkout / ".review/workflow.json").read_text())
        if {"id": workflow.get("taskbook_id"), "revision": workflow.get("taskbook_revision")} != binding["taskbook"]:
            raise EvidencePolicyError("admitted_taskbook_mismatch")
        taskbook_path = str(workflow.get("taskbook") or "")
        if not taskbook_path or _git(runner, checkout, "rev-parse", f"{receipt['tested_head']}:{taskbook_path}") != receipt["taskbook_blob"]:
            raise EvidencePolicyError("admitted_taskbook_blob_mismatch")
        check_ids = {item["id"] for item in policy["checks"]}
        dimension_ids = {item["id"] for item in binding["review_dimensions"]}

        parent = _git(runner, checkout, "rev-parse", f"{current_head}^")
        if parent != receipt["tested_head"]:
            raise EvidencePolicyError("head_mismatch")
        final_delta = _git(runner, checkout, "diff", "--name-status", parent, current_head).splitlines()
        if len(final_delta) != 1 or final_delta[0] not in {
            "A\t.review/developer-evidence.json",
            "M\t.review/developer-evidence.json",
        }:
            raise EvidencePolicyError("non_receipt_final_delta")

        for field, source_path in (("policy_blob", ".review/pr-evidence-policy.json"),
                                   ("binding_blob", ".review/pr-evidence-binding.json")):
            actual = _git(runner, checkout, "rev-parse", f"{parent}:{source_path}")
            if actual != receipt[field]:
                raise EvidencePolicyError(f"{field}_mismatch")
        for source_path, expected in receipt["environment"]["dependency_blobs"].items():
            actual = _git(runner, checkout, "rev-parse", f"{parent}:{source_path}")
            if actual != expected:
                raise EvidencePolicyError("dependency_mismatch")

        current_python = f"{sys.version_info.major}.{sys.version_info.minor}"
        current_platform = "windows" if sys.platform.startswith("win") else (
            "darwin" if sys.platform == "darwin" else "linux"
        )
        environment_ok = (receipt["environment"]["python"] == current_python
                          and receipt["environment"]["platform"] == current_platform)

        ci = json.loads((checkout / ".review-ci.json").read_text())
        ci_commands = [item["argv"] for item in ci.get("checks", [])]
        full_check = next(item for item in policy["checks"] if item["id"] == "repository-full")
        if ci_commands != full_check["commands"]:
            raise EvidencePolicyError("ci_correspondence_mismatch")

        tracked = _git(runner, checkout, "ls-tree", "-r", "--name-only", parent).splitlines()
        if any(not any(_matches(path, rule["glob"]) for rule in policy["path_rules"])
               for path in tracked):
            raise EvidencePolicyError("policy_path_incomplete")

        tested_paths = _git(runner, checkout, "diff", "--name-only",
                            receipt["base_head"], receipt["tested_head"]).splitlines()
        tested_selection = select_paths(policy, binding, tested_paths)
        passing_checks, passing_dimensions = receipt_coverage(receipt, policy, binding)
        developer_checks = set(tested_selection.checks) - passing_checks
        developer_dimensions = set(tested_selection.review_dimensions) - passing_dimensions
        rerun: set[str] = set()
        uncovered: set[str] = set()
        reasons.extend(tested_selection.reasons)
        full = False
        if not environment_ok:
            developer_checks.update(check_ids)
            reasons.append("environment_mismatch")

        try:
            ancestry = runner(["git", "merge-base", "--is-ancestor", receipt["base_head"], current_base], cwd=checkout)
        except Exception as exc:
            raise EvidencePolicyError("base_relation_unknown") from exc
        if getattr(ancestry, "returncode", 0) != 0:
            raise EvidencePolicyError("base_relation_unknown")
        if current_base != receipt["base_head"]:
            try:
                base_paths = _git(runner, checkout, "diff", "--name-only",
                                  receipt["base_head"], current_base).splitlines()
            except Exception as exc:
                raise EvidencePolicyError("base_relation_unknown") from exc
            base_selection = select_paths(policy, binding, base_paths)
            rerun.update(base_selection.checks)
            uncovered.update(base_selection.review_dimensions)
            reasons.extend(f"base:{reason}" for reason in base_selection.reasons)
            full = full or base_selection.full
        if repair_paths:
            repair_selection = select_paths(policy, binding, repair_paths)
            rerun.update(set(repair_selection.checks) - passing_checks)
            uncovered.update(set(repair_selection.review_dimensions) - passing_dimensions)
            reasons.extend(f"repair:{reason}" for reason in repair_selection.reasons)
            full = full or repair_selection.full

        inherited_checks = passing_checks - rerun
        inherited_dimensions = passing_dimensions - uncovered
        status = ("developer_action_required" if developer_checks or developer_dimensions else
                  "integration_verification_required" if rerun or uncovered else "applicable")
        return {
            "status": status,
            "full": full,
            "inherited_checks": sorted(inherited_checks),
            "rerun_checks": sorted(rerun),
            "inherited_review_dimensions": sorted(inherited_dimensions),
            "uncovered_review_dimensions": sorted(uncovered),
            "developer_checks": sorted(developer_checks),
            "developer_review_dimensions": sorted(developer_dimensions),
            "reasons": reasons,
        }
    except Exception as exc:
        reason = str(exc)
        integration_unknown = reason == "base_relation_unknown"
        return {
            "status": ("integration_verification_required" if integration_unknown
                       else "receipt_unusable"),
            "full": False,
            "inherited_checks": [],
            "rerun_checks": [],
            "inherited_review_dimensions": [],
            "uncovered_review_dimensions": [],
            "developer_checks": [],
            "developer_review_dimensions": [],
            "reasons": [reason],
        }
