from pathlib import Path

from lib.report import write_report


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
