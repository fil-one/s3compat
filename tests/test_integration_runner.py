import json
import os
import stat
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from lib.integration_runner import CommandRunner, create_fixture, require_exact_run_prefix, verify_fixture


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
    _executable(tmp_path / "bad", "exit 9\n")
    _executable(tmp_path / "slow", "sleep 2\n")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    runner = CommandRunner(timeout_seconds=0.5)
    assert runner.run(["ok"], capture_version=True).version == "1.2.3"
    assert runner.run(["bad"]).code == "Exit9"
    assert runner.run(["slow"]).code == "Timeout"
    assert runner.run(["missing-integration-tool"]).state == "skipped"


def test_command_runner_rejects_unallowlisted_environment() -> None:
    with pytest.raises(ValueError):
        CommandRunner().run(["true"], {"SECRET_NOT_ALLOWED": "value"})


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
