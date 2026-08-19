from pathlib import Path
import json

from lib.report import write_report
from lib.logger import Logger


def test_report_is_deterministic(tmp_path: Path) -> None:
    entries = [
        {"op": "put_object", "status": "ok", "elapsed_s": 0.25},
        {"op": "get_object", "status": "skipped", "reason": "fixture"},
    ]
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"

    first_text = write_report("Fixture", "fixture", "20260818_000000", entries, first)
    second_text = write_report("Fixture", "fixture", "20260818_000000", entries, second)

    assert first_text == second_text
    for suffix in (".txt", ".md", ".html"):
        assert first.with_suffix(suffix).read_bytes() == second.with_suffix(suffix).read_bytes()
    assert first.with_suffix(".json").read_bytes() == second.with_suffix(".json").read_bytes()


def test_public_json_uses_an_allowlist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("S3_ENDPOINT", "https://public.example.test/path?secret=yes")
    output = tmp_path / "result.txt"
    hostile = "AKIAABCDEFGHIJKLMNOP /Users/alice/private bucket-name?X-Amz-Signature=secret"
    write_report(
        "Fixture", "fixture", "20260818_000000",
        [{
            "op": "put_object", "status": "err", "elapsed_s": 1,
            "error_code": "AccessDenied", "error_message": hostile,
            "response_body": {"secret": hostile}, "command": hostile,
            "key": hostile, "bucket": hostile, "traceback": hostile,
        }],
        output,
    )
    raw = output.with_suffix(".json").read_text()
    assert hostile not in raw
    assert "X-Amz-Signature" not in raw
    assert json.loads(raw)["checks"] == [{
        "code": "AccessDenied", "duration_ms": 1000,
        "id": "put_object", "state": "failed",
    }]


def test_json_matches_schema(tmp_path: Path) -> None:
    from jsonschema import Draft202012Validator, FormatChecker

    output = tmp_path / "result.txt"
    write_report("Fixture", "fixture", "20260818_000000", [], output, interrupted=True)
    schema = json.loads((Path("schemas") / "result-v1.schema.json").read_text())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(
        json.loads(output.with_suffix(".json").read_text())
    )


def test_logger_checkpoints_incomplete_publishable_result(tmp_path: Path) -> None:
    logger = Logger("fixture", tmp_path)
    initial = json.loads(logger.report_file.with_suffix(".json").read_text())
    assert initial["run"]["completed"] is False
    logger.success("safe_check")
    checkpoint = json.loads(logger.report_file.with_suffix(".json").read_text())
    assert checkpoint["summary"]["passed"] == 1
    logger.write_report("Fixture")
    final = json.loads(logger.report_file.with_suffix(".json").read_text())
    assert final["run"]["completed"] is True
