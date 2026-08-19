"""Safe lifecycle primitives for backup and restore integration checks."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


ALLOWED_ENV = frozenset({
    "PATH", "LANG", "LC_ALL", "TMPDIR", "HOME",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION",
    "RCLONE_CONFIG", "RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_REPOSITORY",
})
VERSION_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}")


@dataclass(frozen=True)
class CommandResult:
    state: str
    code: str
    version: str | None = None


class CommandRunner:
    def __init__(self, timeout_seconds: float = 120.0):
        self.timeout_seconds = timeout_seconds

    def run(self, argv: list[str], extra_env: dict[str, str] | None = None, *, capture_version: bool = False) -> CommandResult:
        if not argv or shutil.which(argv[0]) is None:
            return CommandResult("skipped", "ToolMissing")
        env = {key: value for key, value in os.environ.items() if key in ALLOWED_ENV}
        for key, value in (extra_env or {}).items():
            if key not in ALLOWED_ENV:
                raise ValueError(f"environment variable is not allowlisted: {key}")
            env[key] = value
        try:
            completed = subprocess.run(
                argv, shell=False, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=self.timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult("error", "Timeout")
        except OSError as exc:
            return CommandResult("error", type(exc).__name__)
        if completed.returncode:
            return CommandResult("failed", f"Exit{completed.returncode}")
        parsed_version = None
        if capture_version:
            match = VERSION_PATTERN.search(completed.stdout[:256])
            parsed_version = match.group(0) if match else None
        return CommandResult("passed", "OK", parsed_version)


def create_fixture(root: Path) -> dict[str, dict[str, object]]:
    root.mkdir(parents=True, exist_ok=True)
    payloads = {"small.txt": b"fil-one integration fixture\n", "nested/data.bin": bytes(range(256)) * 16}
    manifest = {}
    for relative, payload in payloads.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        manifest[relative] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    return manifest


def verify_fixture(root: Path, manifest: dict[str, dict[str, object]]) -> bool:
    for relative, expected in manifest.items():
        path = root / relative
        if not path.is_file() or path.stat().st_size != expected["size"]:
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]:
            return False
    return True


def require_exact_run_prefix(prefix: str, run_id: str) -> None:
    expected = f"enterprise-validation/{run_id}/"
    if prefix != expected or not prefix.endswith("/"):
        raise ValueError("cleanup prefix is not the exact run prefix")


class Adapter(Protocol):
    name: str
    def version(self) -> CommandResult: ...
    def upload(self, source: Path) -> CommandResult: ...
    def list_remote(self) -> CommandResult: ...
    def restore(self, target: Path) -> CommandResult: ...
    def integrity(self, source: Path, restored: Path) -> CommandResult: ...
    def cleanup(self) -> CommandResult: ...


class RcloneAdapter:
    name = "rclone"
    def __init__(self, runner: CommandRunner, remote: str):
        self.runner, self.remote = runner, remote.rstrip("/")
    def version(self): return self.runner.run(["rclone", "version"], capture_version=True)
    def upload(self, source): return self.runner.run(["rclone", "copy", str(source), self.remote])
    def list_remote(self): return self.runner.run(["rclone", "lsjson", self.remote])
    def restore(self, target): return self.runner.run(["rclone", "copy", self.remote, str(target)])
    def integrity(self, source, restored): return self.runner.run(["rclone", "check", "--download", str(source), self.remote])
    def cleanup(self): return self.runner.run(["rclone", "purge", self.remote])


class ResticAdapter:
    name = "restic"
    def __init__(self, runner: CommandRunner): self.runner = runner
    def version(self): return self.runner.run(["restic", "version"], capture_version=True)
    def upload(self, source): return self.runner.run(["restic", "backup", str(source)])
    def list_remote(self): return self.runner.run(["restic", "snapshots", "--json"])
    def restore(self, target): return self.runner.run(["restic", "restore", "latest", "--target", str(target)])
    def integrity(self, source, restored): return self.runner.run(["restic", "check", "--read-data"])
    def cleanup(self): return self.runner.run(["restic", "forget", "--prune", "--keep-last", "0"])


def run_lifecycle(adapter: Adapter) -> tuple[list[dict], dict]:
    entries: list[dict] = []
    cleanup = {"attempted": False, "state": "not_tested"}
    with tempfile.TemporaryDirectory(prefix="s3compat-integration-") as temp:
        root = Path(temp)
        source, restored = root / "source", root / "restored"
        manifest = create_fixture(source)
        try:
            for operation, action in (
                ("version", adapter.version), ("upload", lambda: adapter.upload(source)),
                ("remote_listing", adapter.list_remote),
            ):
                result = action()
                entries.append({"op": operation, "state": result.state, "error_code": result.code})
                if result.state != "passed":
                    return entries, cleanup
            shutil.rmtree(source)
            result = adapter.restore(restored)
            entries.append({"op": "restore", "state": result.state, "error_code": result.code})
            if result.state == "passed":
                entries.append({"op": "sha256_size_compare", "state": "passed" if verify_fixture(restored, manifest) else "failed", "error_code": "OK" if verify_fixture(restored, manifest) else "ChecksumMismatch"})
                native = adapter.integrity(restored, restored)
                entries.append({"op": "native_integrity", "state": native.state, "error_code": native.code})
        except KeyboardInterrupt:
            entries.append({"op": "interruption", "state": "error", "error_code": "KeyboardInterrupt"})
        finally:
            cleanup["attempted"] = True
            result = adapter.cleanup()
            cleanup["state"] = result.state
            entries.append({"op": "cleanup_exact_prefix", "state": result.state, "error_code": result.code})
    return entries, cleanup
