import json
import os
import stat
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from lib.integration_runner import Boto3Adapter, CommandRunner, create_fixture, delete_exact_prefix, require_exact_run_prefix, run_lifecycle, validate_runtime_target, verify_fixture


def test_catalog_has_exactly_supplied_21_subjects_and_no_commands() -> None:
    catalog = yaml.safe_load(Path("integrations/catalog.yaml").read_text())
    schema = json.loads(Path("schemas/integration-catalog-v1.schema.json").read_text())
    Draft202012Validator(schema).validate(catalog)
    assert len({item["id"] for item in catalog["integrations"]}) == 21
    assert "command" not in Path("integrations/catalog.yaml").read_text().lower()


def _executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_command_runner_handles_success_nonzero_timeout_and_missing(tmp_path: Path, monkeypatch) -> None:
    _executable(tmp_path / "ok", "echo 'tool 1.2.3'\n")
    _executable(tmp_path / "stderr-version", "echo 'tool 2.3.4' >&2\n")
    _executable(tmp_path / "bad", "exit 9\n")
    _executable(tmp_path / "slow", "sleep 2\n")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    runner = CommandRunner(timeout_seconds=0.5)
    assert runner.run(["ok"], capture_version=True).version == "1.2.3"
    assert runner.run(["stderr-version"], capture_version=True).version == "2.3.4"
    assert runner.run(["bad"]).code == "Exit9"
    assert runner.run(["slow"]).code == "Timeout"
    assert runner.run(["missing-integration-tool"]).state == "skipped"


def test_command_runner_rejects_unallowlisted_environment() -> None:
    with pytest.raises(ValueError):
        CommandRunner().run(["true"], {"SECRET_NOT_ALLOWED": "value"})


def test_command_runner_isolates_child_home(tmp_path: Path, monkeypatch) -> None:
    _executable(tmp_path / "homecheck", "[ \"$HOME\" = \"sentinel\" ] && exit 7 || exit 0\n")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", "sentinel")
    assert CommandRunner().run(["homecheck"]).state == "passed"


def test_fixture_detects_checksum_mismatch(tmp_path: Path) -> None:
    manifest = create_fixture(tmp_path)
    assert verify_fixture(tmp_path, manifest)
    (tmp_path / "small.txt").write_text("changed")
    assert not verify_fixture(tmp_path, manifest)


def test_cleanup_requires_exact_prefix() -> None:
    require_exact_run_prefix("enterprise-validation/run-1/", "run-1")
    for unsafe in ("", "/", "enterprise-validation/", "enterprise-validation/run-1/extra/"):
        with pytest.raises(ValueError):
            require_exact_run_prefix(unsafe, "run-1")


def test_delete_exact_prefix_never_deletes_siblings() -> None:
    class Paginator:
        def paginate(self, **_kwargs):
            yield {"Contents": [{"Key": "enterprise-validation/run-1/a"}, {"Key": "enterprise-validation/run-10/b"}]}
    class Client:
        deleted = []
        def get_paginator(self, _name): return Paginator()
        def delete_objects(self, **kwargs): self.deleted.extend(item["Key"] for item in kwargs["Delete"]["Objects"])
    client = Client()
    result = delete_exact_prefix(client, "bucket", "enterprise-validation/run-1/", "run-1")
    assert result.state == "passed"
    assert client.deleted == ["enterprise-validation/run-1/a"]


def test_runtime_target_rejects_credentials_plaintext_and_unsafe_bucket() -> None:
    validate_runtime_target("https://storage.example/", "eu-west-1", "test-bucket")
    for endpoint, region, bucket in (
        ("http://storage.example", "eu-west-1", "test-bucket"),
        ("https://user:secret@storage.example", "eu-west-1", "test-bucket"),
        ("https://storage.example/path", "eu-west-1", "test-bucket"),
        ("https://storage.example", "internal-1", "test-bucket"),
        ("https://storage.example", "eu-west-1", "bucket/other"),
    ):
        with pytest.raises(ValueError):
            validate_runtime_target(endpoint, region, bucket)


def test_boto3_restore_ignores_absolute_and_parent_paths(tmp_path: Path) -> None:
    prefix = "enterprise-validation/run-1/"

    class Paginator:
        def paginate(self, **_kwargs):
            yield {"Contents": [
                {"Key": prefix + "/absolute"},
                {"Key": prefix + "../parent"},
                {"Key": prefix + "safe.txt"},
            ]}

    class Client:
        def get_paginator(self, _name): return Paginator()
        def download_file(self, _bucket, key, path): Path(path).write_text(key)

    adapter = Boto3Adapter(Client(), "test-bucket", prefix)
    assert adapter.restore(tmp_path).state == "passed"
    assert [path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_file()] == ["safe.txt"]


def test_cleanup_exception_is_recorded_without_losing_primary_results() -> None:
    class Adapter:
        def version(self): return type("Result", (), {"state": "passed", "code": "OK", "version": "1.2.3"})()
        def upload(self, _source): return type("Result", (), {"state": "failed", "code": "UploadFailed"})()
        def list_remote(self): raise AssertionError("upload failure should short-circuit listing")
        def cleanup(self): raise RuntimeError("raw secret must not escape")

    lifecycle = run_lifecycle(Adapter())
    entries = lifecycle[0] if isinstance(lifecycle, tuple) else lifecycle
    assert entries[-1] == {"op": "cleanup_exact_prefix", "state": "failed", "error_code": "RuntimeError"}
