"""Versioned, publishable result artifacts.

This module never serializes caller entries directly. Only explicitly safe
fields are copied into the public artifact; detailed operational logs remain
local and are not suitable for publication.
"""

from __future__ import annotations

import json
import os
import platform
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlparse

from jsonschema import Draft202012Validator


SCHEMA_VERSION = "1.0.0"
RESULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas/result-v1.schema.json"
RESULT_SCHEMA = json.loads(RESULT_SCHEMA_PATH.read_text(encoding="utf-8"))
EVIDENCE_STATES = frozenset({"passed", "failed", "error", "skipped", "not_tested"})
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REGION = re.compile(r"^[a-z]{2}(?:-gov)?-[a-z]+-\d$")
_HARNESS_ERRORS = frozenset({
    "ConnectionError", "ConnectTimeout", "DNSFailure", "EndpointConnectionError",
    "KeyboardInterrupt", "ReadTimeout", "TimeoutError", "ToolMissing",
})


@dataclass(frozen=True)
class CheckResult:
    id: str
    state: str
    duration_ms: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class CleanupResult:
    state: str
    attempted: bool


@dataclass(frozen=True)
class RunMetadata:
    suite: str
    run_id: str
    region: str | None
    endpoint_hostname: str | None
    started_at: str
    finished_at: str
    completed: bool
    interrupted: bool
    tool_versions: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Evidence:
    """A schema-valid, completed, region-tagged result artifact loaded from disk."""

    path: str
    suite: str
    region: str
    finished_at: datetime
    checks: dict[str, str]
    tool_versions: dict[str, str]


@dataclass(frozen=True)
class ResultArtifact:
    schema_version: str
    run: RunMetadata
    summary: dict[str, int]
    cleanup: CleanupResult
    checks: list[CheckResult]

    def to_dict(self) -> dict:
        return asdict(self)


def _safe_token(value: object, fallback: str) -> str:
    candidate = str(value or "")
    return candidate if _SAFE_TOKEN.fullmatch(candidate) else fallback


def _state(entry: dict) -> str:
    raw = entry.get("state", entry.get("status"))
    if raw in EVIDENCE_STATES:
        return raw
    if raw == "ok":
        return "passed"
    if raw == "err":
        error_type = str(entry.get("error_type", ""))
        return "error" if error_type in _HARNESS_ERRORS else "failed"
    return "error"


def _duration_ms(entry: dict) -> int | None:
    try:
        value = round(float(entry["elapsed_s"]) * 1000)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return value if 0 <= value <= 86_400_000 else None


def _code(entry: dict) -> str | None:
    value = entry.get("error_code") or entry.get("error_type") or entry.get("reason_code")
    if value is None:
        return None
    return _safe_token(value, "redacted")


def _timestamp(run_id: str) -> str:
    try:
        parsed = datetime.strptime(run_id, "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
        return parsed.isoformat().replace("+00:00", "Z")
    except ValueError:
        return "1970-01-01T00:00:00Z"


def _region() -> str | None:
    value = os.environ.get("S3_REGION") or os.environ.get("AWS_REGION")
    return value if value and _REGION.fullmatch(value) else None


def sanitized_endpoint_hostname() -> str | None:
    raw = os.environ.get("S3_ENDPOINT")
    if not raw:
        return None
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        not host
        or "." not in host
        or host in {"localhost", "0.0.0.0"}
        or host.endswith((".local", ".internal", ".localhost"))
        or ":" in host
        or not re.fullmatch(r"[a-z0-9.-]+", host)
    ):
        return None
    return host


def _tool_versions() -> dict[str, str]:
    tools = {"python": platform.python_version()}
    for package in ("boto3", "pytest"):
        try:
            tools[package] = version(package)
        except PackageNotFoundError:
            pass
    return tools


def build_result(
    *, suite: str, run_id: str, entries: list[dict], interrupted: bool = False
) -> ResultArtifact:
    checks = [
        CheckResult(
            id=_safe_token(entry.get("op"), "unknown_check"),
            state=_state(entry),
            duration_ms=_duration_ms(entry),
            code=_code(entry),
        )
        for entry in entries
    ]
    summary = {state: sum(check.state == state for check in checks) for state in sorted(EVIDENCE_STATES)}
    cleanup_checks = [check for check in checks if "cleanup" in check.id.lower()]
    cleanup_state = "not_tested"
    if cleanup_checks:
        cleanup_state = "passed" if all(check.state == "passed" for check in cleanup_checks) else "failed"
    timestamp = _timestamp(run_id)
    tool_versions = _tool_versions()
    for entry in entries:
        if entry.get("op") != "version" or entry.get("tool_version") is None:
            continue
        candidate = str(entry["tool_version"])
        if _SAFE_TOKEN.fullmatch(candidate):
            tool_versions[_safe_token(suite, "integration_tool")] = candidate
    return ResultArtifact(
        schema_version=SCHEMA_VERSION,
        run=RunMetadata(
            suite=_safe_token(suite, "unknown_suite"),
            run_id=_safe_token(run_id, "unknown_run"),
            region=_region(),
            endpoint_hostname=sanitized_endpoint_hostname(),
            started_at=timestamp,
            finished_at=timestamp,
            completed=not interrupted,
            interrupted=interrupted,
            tool_versions=tool_versions,
        ),
        summary=summary,
        cleanup=CleanupResult(state=cleanup_state, attempted=bool(cleanup_checks)),
        checks=checks,
    )


def write_json_result(
    path: Path, *, suite: str, run_id: str, entries: list[dict], interrupted: bool = False
) -> None:
    artifact = build_result(suite=suite, run_id=run_id, entries=entries, interrupted=interrupted)
    path.write_text(json.dumps(artifact.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def load_evidence(results: Path) -> tuple[list[Evidence], list[dict]]:
    """Load every schema-valid result under ``results``; report the rest as diagnostics."""
    evidence: list[Evidence] = []
    diagnostics: list[dict] = []
    for path in sorted(results.rglob("*.json")) if results.exists() else []:
        rel = path.relative_to(results).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            Draft202012Validator(RESULT_SCHEMA).validate(data)
            region = data["run"]["region"]
            if not region or not data["run"]["completed"]:
                diagnostics.append({"path": rel, "reason": "incomplete_or_regionless"})
                continue
            evidence.append(Evidence(
                path=rel,
                suite=data["run"]["suite"],
                region=region,
                finished_at=parse_time(data["run"]["finished_at"]),
                checks={check["id"]: check["state"] for check in data["checks"]},
                tool_versions=data["run"]["tool_versions"],
            ))
        except Exception as exc:
            diagnostics.append({"path": rel, "reason": "invalid", "detail": type(exc).__name__})
    return evidence, diagnostics
