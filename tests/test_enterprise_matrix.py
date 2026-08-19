import json
from datetime import datetime
from pathlib import Path

import yaml

from lib.results import build_result
from tools.build_enterprise_matrix import build_matrix, render_markdown


AS_OF = datetime.fromisoformat("2026-08-18T00:00:00+00:00")


def _write_manifests(tmp_path: Path, declaration: str = "supported", required_tests: tuple[str, ...] = ("one", "two")) -> tuple[Path, Path, Path]:
    requirements = {
        "schema_version": 1,
        "capabilities": [{
            "id": "fixture", "title": "Fixture", "target": "target",
            "requirement_level": "required", "required_tests": list(required_tests),
            "required_regions": ["eu-west-1", "us-east-1"], "max_evidence_age_days": 30,
        }],
    }
    targets = {"schema_version": 1, "targets": [{"id": "target", "label": "Target", "regions": ["eu-west-1", "us-east-1"]}]}
    declarations = {"schema_version": 1, "declarations": [{"capability": "fixture", "status": declaration}]}
    paths = tuple(tmp_path / name for name in ("requirements.yaml", "targets.yaml", "declarations.yaml"))
    for path, value in zip(paths, (requirements, targets, declarations)):
        path.write_text(yaml.safe_dump(value))
    return paths


def _evidence(path: Path, region: str, run_id: str, state: str = "passed") -> None:
    artifact = build_result(
        suite="fixture", run_id=run_id,
        entries=[{"op": "one", "state": state}, {"op": "two", "state": "passed"}],
    ).to_dict()
    artifact["run"]["region"] = region
    path.write_text(json.dumps(artifact))


def test_requires_current_evidence_in_every_region(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    _evidence(results / "eu.json", "eu-west-1", "20260817_000000")
    partial = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert partial["rows"][0]["status"] == "not_tested"
    _evidence(results / "us.json", "us-east-1", "20260817_000000")
    complete = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert complete["rows"][0]["status"] == "tested"
    assert complete["audience"] == "internal"
    assert complete["publication_status"] == "not_for_publication"
    assert render_markdown(complete) == (
        "# Enterprise compatibility matrix\n\n"
        "Evidence evaluated as of 2026-08-18T00:00:00Z.\n\n"
        "| Capability | Requirement | Status | Regional evidence |\n"
        "| --- | --- | --- | --- |\n"
        "| Fixture | Required | Tested | eu-west-1: Tested; us-east-1: Tested |\n\n"
        '"Tested" requires complete, schema-valid, current evidence in every required region.\n'
    )


def test_stale_failure_and_unsupported_stay_distinct(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    _evidence(results / "eu.json", "eu-west-1", "20260101_000000")
    _evidence(results / "us.json", "us-east-1", "20260817_000000", "failed")
    matrix = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert [item["status"] for item in matrix["rows"][0]["regions"]] == ["stale", "failed"]
    assert matrix["rows"][0]["status"] == "failed"
    declarations.write_text(yaml.safe_dump({"schema_version": 1, "declarations": [{"capability": "fixture", "status": "unsupported"}]}))
    unsupported = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert unsupported["rows"][0]["status"] == "unsupported"


def test_evidence_expires_at_the_exact_age_threshold(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    for region in ("eu-west-1", "us-east-1"):
        _evidence(results / f"{region}.json", region, "20260718_235959")
    matrix = build_matrix(
        results=results,
        requirements=requirements,
        targets=targets,
        declarations=declarations,
        as_of=AS_OF,
    )
    assert matrix["rows"][0]["status"] == "stale"


def test_future_dated_evidence_is_an_error(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    _evidence(results / "eu.json", "eu-west-1", "20260819_000000")
    _evidence(results / "us.json", "us-east-1", "20260819_000000")
    matrix = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert matrix["rows"][0]["status"] == "error"


def test_unknown_declaration_without_evidence_renders_as_pending(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path, declaration="unknown")
    matrix = build_matrix(results=tmp_path / "results", requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert matrix["rows"][0]["status"] == "not_tested"
    assert "| Fixture | Required | Documented as supported; harness evidence pending | eu-west-1: Pending; us-east-1: Pending |" in render_markdown(matrix)


def test_checked_in_example_result_is_valid_evidence(tmp_path: Path) -> None:
    requirements, targets, declarations = _write_manifests(tmp_path, required_tests=("put_object", "get_object", "head_object"))
    results = tmp_path / "results"
    results.mkdir()
    example = json.loads(Path("tests/fixtures/results/example_report.json").read_text())
    for region in ("eu-west-1", "us-east-1"):
        example["run"]["region"] = region
        (results / f"{region}.json").write_text(json.dumps(example))
    matrix = build_matrix(results=results, requirements=requirements, targets=targets, declarations=declarations, as_of=AS_OF)
    assert matrix["diagnostics"] == []
    assert matrix["rows"][0]["status"] == "tested"
