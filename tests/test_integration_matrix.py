import json
from pathlib import Path

from lib.results import build_result
from tools.build_integration_matrix import build, markdown


def test_without_live_evidence_does_not_claim_verified(tmp_path: Path) -> None:
    matrix = build(Path("integrations/catalog.yaml"), Path("integrations/status-declarations.yaml"), tmp_path)
    statuses = {row["id"]: row["status"] for row in matrix["rows"]}
    assert statuses["rclone"] == "Not currently tested"
    assert statuses["snowflake-external-stages"] == "Not currently supported"
    assert "FIL-" not in markdown(matrix)
    assert matrix["audience"] == "internal"
    assert matrix["publication_status"] == "not_for_publication"


def test_filenames_and_incomplete_checks_cannot_spoof_verified(tmp_path: Path) -> None:
    for region in ("eu-west-1", "us-east-1"):
        artifact = build_result(suite="unrelated", run_id="20260818_000000", entries=[{"op": "restore", "state": "passed"}]).to_dict()
        artifact["run"]["region"] = region
        (tmp_path / f"rclone-{region}.json").write_text(json.dumps(artifact))
    matrix = build(Path("integrations/catalog.yaml"), Path("integrations/status-declarations.yaml"), tmp_path)
    statuses = {row["id"]: row["status"] for row in matrix["rows"]}
    assert statuses["rclone"] == "Not currently tested"


def _live_evidence(path: Path, region: str, sha256_state: str, native_state: str) -> None:
    artifact = build_result(suite="rclone", run_id="20260818_000000", entries=[
        {"op": "version", "state": "passed", "tool_version": "1.70.3"},
        {"op": "restore", "state": "passed"},
        {"op": "sha256_size_compare", "state": sha256_state},
        {"op": "native_integrity", "state": native_state},
        {"op": "cleanup_exact_prefix", "state": "passed"},
    ]).to_dict()
    artifact["run"]["region"] = region
    path.write_text(json.dumps(artifact))


def test_skipped_native_integrity_does_not_block_verified_but_failed_checksum_does(tmp_path: Path) -> None:
    for region in ("eu-west-1", "us-east-1"):
        _live_evidence(tmp_path / f"{region}.json", region, "passed", "skipped")
    matrix = build(Path("integrations/catalog.yaml"), Path("integrations/status-declarations.yaml"), tmp_path)
    assert {row["id"]: row["status"] for row in matrix["rows"]}["rclone"] == "Verified"
    _live_evidence(tmp_path / "us-east-1.json", "us-east-1", "failed", "skipped")
    matrix = build(Path("integrations/catalog.yaml"), Path("integrations/status-declarations.yaml"), tmp_path)
    assert {row["id"]: row["status"] for row in matrix["rows"]}["rclone"] == "Preview"


def test_missing_named_tool_version_cannot_claim_verified(tmp_path: Path) -> None:
    for region in ("eu-west-1", "us-east-1"):
        artifact = build_result(suite="rclone", run_id="20260818_000000", entries=[
            {"op": "restore", "state": "passed"},
            {"op": "sha256_size_compare", "state": "passed"},
            {"op": "cleanup_exact_prefix", "state": "passed"},
        ]).to_dict()
        artifact["run"]["region"] = region
        (tmp_path / f"{region}.json").write_text(json.dumps(artifact))
    matrix = build(Path("integrations/catalog.yaml"), Path("integrations/status-declarations.yaml"), tmp_path)
    assert {row["id"]: row["status"] for row in matrix["rows"]}["rclone"] == "Not currently tested"
