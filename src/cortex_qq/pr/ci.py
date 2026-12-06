from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any


CONFIG_PATH = ".review-ci.json"
OUTPUT_LIMIT = 64 * 1024


class CIConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CICheck:
    name: str
    argv: tuple[str, ...]
    timeout_seconds: int


@dataclass(frozen=True)
class CICheckResult:
    name: str
    argv: tuple[str, ...]
    passed: bool
    returncode: int | None
    elapsed_seconds: float
    stdout: str
    stderr: str
    output_sha256: str
    timed_out: bool = False


@dataclass(frozen=True)
class CIRun:
    passed: bool
    checks: tuple[CICheckResult, ...]

    def summary(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": [
                {
                    "name": item.name,
                    "argv": list(item.argv),
                    "passed": item.passed,
                    "returncode": item.returncode,
                    "elapsed_seconds": round(item.elapsed_seconds, 3),
                    "stdout": item.stdout,
                    "stderr": item.stderr,
                    "output_sha256": item.output_sha256,
                    "timed_out": item.timed_out,
                }
                for item in self.checks
            ],
        }


def _read_checks(checkout: Path, default_timeout: int) -> tuple[CICheck, ...]:
    path = checkout / CONFIG_PATH
    if path.is_symlink() or not path.is_file():
        raise CIConfigError(f"{CONFIG_PATH} must be a regular non-symlink file")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CIConfigError(f"cannot read {CONFIG_PATH}: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "checks"}:
        raise CIConfigError("CI configuration fields do not match schema v1")
    if raw.get("schema_version") != 1:
        raise CIConfigError("unsupported CI schema")
    rows = raw.get("checks")
    if not isinstance(rows, list) or not rows:
        raise CIConfigError("checks must be a non-empty list")
    checks: list[CICheck] = []
    names: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) - {"name", "argv", "timeout_seconds"}:
            raise CIConfigError(f"checks[{index}] has unsupported fields")
        name = str(row.get("name") or "").strip()
        argv = row.get("argv")
        timeout = row.get("timeout_seconds", default_timeout)
        if not name or name in names:
            raise CIConfigError(f"checks[{index}].name is empty or duplicate")
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        ):
            raise CIConfigError(f"checks[{index}].argv must be a non-empty string list")
        if not isinstance(timeout, int) or not 1 <= timeout <= 7200:
            raise CIConfigError(f"checks[{index}].timeout_seconds is invalid")
        names.add(name)
        checks.append(CICheck(name, tuple(argv), min(timeout, default_timeout)))
    return tuple(checks)


def _clip(value: bytes) -> str:
    if len(value) <= OUTPUT_LIMIT:
        return value.decode("utf-8", errors="replace")
    tail = value[-OUTPUT_LIMIT:]
    return "<output-truncated>\n" + tail.decode("utf-8", errors="replace")


def run_ci(checkout: str | Path, *, default_timeout_seconds: int) -> CIRun:
    """Run repository-declared argv checks without invoking a shell."""

    root = Path(checkout).resolve(strict=True)
    results: list[CICheckResult] = []
    for check in _read_checks(root, default_timeout_seconds):
        argv = list(check.argv)
        if argv[0] in {"python", "python3"}:
            argv[0] = sys.executable
        started = time.monotonic()
        timed_out = False
        try:
            process = subprocess.run(
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=check.timeout_seconds,
                check=False,
                shell=False,
            )
            returncode: int | None = process.returncode
            stdout = process.stdout
            stderr = process.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = None
            stdout = exc.stdout or b""
            stderr = exc.stderr or b""
        elapsed = time.monotonic() - started
        digest = hashlib.sha256(stdout + b"\0" + stderr).hexdigest()
        result = CICheckResult(
            name=check.name,
            argv=check.argv,
            passed=returncode == 0 and not timed_out,
            returncode=returncode,
            elapsed_seconds=elapsed,
            stdout=_clip(stdout),
            stderr=_clip(stderr),
            output_sha256=digest,
            timed_out=timed_out,
        )
        results.append(result)
        if not result.passed:
            break
    return CIRun(
        passed=bool(results) and all(item.passed for item in results),
        checks=tuple(results),
    )
