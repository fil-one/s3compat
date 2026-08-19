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
from urllib.parse import urlparse

from boto3.s3.transfer import TransferConfig


ALLOWED_ENV = frozenset({
    "PATH", "LANG", "LC_ALL", "TMPDIR",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION",
    "RCLONE_CONFIG", "RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_REPOSITORY",
    "RCLONE_CONFIG_FILONE_TYPE", "RCLONE_CONFIG_FILONE_PROVIDER",
    "RCLONE_CONFIG_FILONE_ACCESS_KEY_ID", "RCLONE_CONFIG_FILONE_SECRET_ACCESS_KEY",
    "RCLONE_CONFIG_FILONE_ENDPOINT", "RCLONE_CONFIG_FILONE_REGION",
    "RCLONE_CONFIG_FILONE_FORCE_PATH_STYLE",
})
VERSION_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}")
REGION_PATTERN = re.compile(r"^[a-z]{2}(?:-gov)?-[a-z]+-\d$")
BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")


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
            with tempfile.TemporaryDirectory(prefix="s3compat-child-home-") as child_home:
                # Prevent AWS/rclone/restic from discovering user config or credentials.
                env["HOME"] = child_home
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
            match = VERSION_PATTERN.search((completed.stdout + "\n" + completed.stderr)[:512])
            parsed_version = match.group(0) if match else None
        return CommandResult("passed", "OK", parsed_version)


def create_fixture(root: Path) -> dict[str, dict[str, object]]:
    root.mkdir(parents=True, exist_ok=True)
    payloads = {
        "small.txt": b"fil-one integration fixture\n",
        "nested/data.bin": bytes(range(256)) * 16,
        # Above the common 8 MiB CLI threshold to exercise automatic multipart.
        "multipart.bin": (b"fil-one-multipart-fixture\n" * 393217)[:9 * 1024 * 1024],
    }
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


def validate_runtime_target(endpoint: str, region: str, bucket: str) -> None:
    parsed = urlparse(endpoint)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
    ):
        raise ValueError("endpoint must be a credential-free HTTPS origin")
    if not REGION_PATTERN.fullmatch(region):
        raise ValueError("invalid public region ID")
    if not BUCKET_PATTERN.fullmatch(bucket):
        raise ValueError("invalid test bucket name")


class Adapter(Protocol):
    name: str
    def version(self) -> CommandResult: ...
    def upload(self, source: Path) -> CommandResult: ...
    def list_remote(self) -> CommandResult: ...
    def restore(self, target: Path) -> CommandResult: ...
    def integrity(self, local: Path) -> CommandResult: ...
    def cleanup(self) -> CommandResult: ...


class RcloneAdapter:
    name = "rclone"
    def __init__(self, runner: CommandRunner, remote: str, env: dict[str, str] | None = None):
        self.runner, self.remote, self.env = runner, remote.rstrip("/"), env or {}
    def version(self): return self.runner.run(["rclone", "version"], self.env, capture_version=True)
    def upload(self, source): return self.runner.run(["rclone", "copy", str(source), self.remote], self.env)
    def list_remote(self): return self.runner.run(["rclone", "lsjson", self.remote], self.env)
    def restore(self, target): return self.runner.run(["rclone", "copy", self.remote, str(target)], self.env)
    def integrity(self, local): return self.runner.run(["rclone", "check", "--download", str(local), self.remote], self.env)
    def cleanup(self): return self.runner.run(["rclone", "purge", self.remote], self.env)


class ResticAdapter:
    name = "restic"
    def __init__(self, runner: CommandRunner, cleanup_callback=None):
        self.runner, self.cleanup_callback = runner, cleanup_callback
        self.source: Path | None = None
    def version(self): return self.runner.run(["restic", "version"], capture_version=True)
    def upload(self, source):
        init = self.runner.run(["restic", "init"])
        if init.state != "passed":
            return init
        self.source = Path(source)
        return self.runner.run(["restic", "backup", str(source)])
    def list_remote(self): return self.runner.run(["restic", "snapshots", "--json"])
    def restore(self, target):
        # latest:<source> restores the backed-up directory at the target root
        # (snapshot:subfolder syntax, restic >= 0.16) so verify_fixture finds files there.
        return self.runner.run(["restic", "restore", f"latest:{self.source}", "--target", str(target)])
    def integrity(self, local): return self.runner.run(["restic", "check", "--read-data"])
    def cleanup(self):
        self.runner.run(["restic", "forget", "--prune", "--keep-last", "0"])
        return self.cleanup_callback() if self.cleanup_callback else CommandResult("failed", "ExactPrefixCleanupUnavailable")


def delete_exact_prefix(client, bucket: str, prefix: str, run_id: str) -> CommandResult:
    try:
        require_exact_run_prefix(prefix, run_id)
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            keys = [{"Key": item["Key"]} for item in page.get("Contents", []) if item["Key"].startswith(prefix)]
            for start in range(0, len(keys), 1000):
                client.delete_objects(Bucket=bucket, Delete={"Objects": keys[start:start + 1000], "Quiet": True})
        return CommandResult("passed", "ExactPrefixDeleted")
    except Exception as exc:
        return CommandResult("failed", type(exc).__name__)


class AwsCliAdapter:
    name = "aws-cli"
    def __init__(self, runner: CommandRunner, bucket: str, prefix: str, endpoint: str, region: str):
        require_exact_run_prefix(prefix, prefix.rstrip("/").split("/")[-1])
        self.runner, self.bucket, self.prefix, self.endpoint, self.region = runner, bucket, prefix, endpoint, region
    def _base(self): return ["--endpoint-url", self.endpoint, "--region", self.region]
    def version(self): return self.runner.run(["aws", "--version"], capture_version=True)
    def upload(self, source): return self.runner.run(["aws", *self._base(), "s3", "cp", str(source), f"s3://{self.bucket}/{self.prefix}", "--recursive"])
    def list_remote(self): return self.runner.run(["aws", *self._base(), "s3api", "list-objects-v2", "--bucket", self.bucket, "--prefix", self.prefix, "--max-items", "100"])
    def restore(self, target): return self.runner.run(["aws", *self._base(), "s3", "cp", f"s3://{self.bucket}/{self.prefix}", str(target), "--recursive"])
    def integrity(self, local): return CommandResult("skipped", "NoNativeIntegrityCommand")
    def cleanup(self): return self.runner.run(["aws", *self._base(), "s3", "rm", f"s3://{self.bucket}/{self.prefix}", "--recursive"])


class S5cmdAdapter:
    name = "s5cmd"
    def __init__(self, runner: CommandRunner, bucket: str, prefix: str, endpoint: str):
        require_exact_run_prefix(prefix, prefix.rstrip("/").split("/")[-1])
        self.runner, self.remote = runner, f"s3://{bucket}/{prefix}"
        self.env = {"AWS_REGION": os.environ.get("AWS_REGION", "us-east-1")}
        self.endpoint = endpoint
    def _run(self, args, **kwargs): return self.runner.run(["s5cmd", "--endpoint-url", self.endpoint, *args], self.env, **kwargs)
    def version(self): return self.runner.run(["s5cmd", "version"], capture_version=True)
    def upload(self, source): return self._run(["cp", f"{source}/*", self.remote])
    def list_remote(self): return self._run(["ls", self.remote])
    def restore(self, target): return self._run(["cp", f"{self.remote}*", str(target)])
    def integrity(self, local): return CommandResult("skipped", "NoNativeIntegrityCommand")
    def cleanup(self): return self._run(["rm", f"{self.remote}*"])


class Boto3Adapter:
    """Reference workflow using boto3 directly."""
    name = "boto3"
    def __init__(self, client, bucket: str, prefix: str):
        require_exact_run_prefix(prefix, prefix.rstrip("/").split("/")[-1])
        self.client, self.bucket, self.prefix = client, bucket, prefix
    def _call(self, action):
        try:
            action()
            return CommandResult("passed", "OK")
        except Exception as exc:
            return CommandResult("failed", type(exc).__name__)
    def version(self):
        import boto3
        return CommandResult("passed", "OK", boto3.__version__)
    def upload(self, source):
        config = TransferConfig(multipart_threshold=8 * 1024 * 1024, multipart_chunksize=5 * 1024 * 1024)
        return self._call(lambda: [self.client.upload_file(str(path), self.bucket, self.prefix + path.relative_to(source).as_posix(), Config=config) for path in sorted(source.rglob("*")) if path.is_file()])
    def list_remote(self): return self._call(lambda: self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix, MaxKeys=100))
    def restore(self, target):
        def action():
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
                for item in page.get("Contents", []):
                    relative = item["Key"][len(self.prefix):]
                    relative_path = Path(relative)
                    if not relative or relative_path.is_absolute() or ".." in relative_path.parts:
                        continue
                    path = target / relative_path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    self.client.download_file(self.bucket, item["Key"], str(path))
        return self._call(action)
    def integrity(self, local): return CommandResult("skipped", "NoNativeIntegrityCommand")
    def cleanup(self):
        def action():
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
                keys = [{"Key": item["Key"]} for item in page.get("Contents", []) if item["Key"].startswith(self.prefix)]
                for start in range(0, len(keys), 1000):
                    self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys[start:start + 1000], "Quiet": True})
        return self._call(action)


def run_lifecycle(adapter: Adapter) -> list[dict]:
    entries: list[dict] = []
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
                entry = {"op": operation, "state": result.state, "error_code": result.code}
                if operation == "version" and result.version:
                    entry["tool_version"] = result.version
                entries.append(entry)
                if result.state != "passed":
                    return entries
            shutil.rmtree(source)
            result = adapter.restore(restored)
            entries.append({"op": "restore", "state": result.state, "error_code": result.code})
            if result.state == "passed":
                matches = verify_fixture(restored, manifest)
                entries.append({"op": "sha256_size_compare", "state": "passed" if matches else "failed", "error_code": "OK" if matches else "ChecksumMismatch"})
                native = adapter.integrity(restored)
                entries.append({"op": "native_integrity", "state": native.state, "error_code": native.code})
        except KeyboardInterrupt:
            entries.append({"op": "interruption", "state": "error", "error_code": "KeyboardInterrupt"})
        finally:
            try:
                result = adapter.cleanup()
            except KeyboardInterrupt:
                result = CommandResult("error", "KeyboardInterrupt")
            except Exception as exc:
                result = CommandResult("failed", type(exc).__name__)
            entries.append({"op": "cleanup_exact_prefix", "state": result.state, "error_code": result.code})
    return entries
