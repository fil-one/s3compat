#!/usr/bin/env python3
"""Build integration status rows. Only live complete evidence can be Verified."""

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.results import load_evidence  # noqa: E402


LABELS = {
    "verified": "Verified", "compatible": "Compatible", "preview": "Preview",
    "unsupported": "Not currently supported", "not_tested": "Not currently tested",
}
REQUIRED_LIVE_CHECKS = frozenset({"restore", "sha256_size_compare", "cleanup_exact_prefix"})
# native_integrity is informational: adapters without a native verify command report it as skipped.
OPTIONAL_LIVE_CHECKS = frozenset({"native_integrity"})
SUITE_ALIASES = {"aws-cli-sdk": "aws-cli"}


def _all_passed(checks: dict[str, str]) -> bool:
    return bool(checks) and all(
        state == "passed" or (check_id in OPTIONAL_LIVE_CHECKS and state == "skipped")
        for check_id, state in checks.items()
    )


def build(catalog_path: Path, declarations_path: Path, results_path: Path) -> dict:
    catalog = yaml.safe_load(catalog_path.read_text())
    declarations = yaml.safe_load(declarations_path.read_text())["declarations"]
    evidence, diagnostics = load_evidence(results_path)
    rows = []
    for item in sorted(catalog["integrations"], key=lambda value: value["id"]):
        expected_suite = SUITE_ALIASES.get(item["id"], item["id"])
        matching = [
            result for result in evidence
            if result.suite == expected_suite
            and expected_suite in result.tool_versions
            and REQUIRED_LIVE_CHECKS <= result.checks.keys()
        ]
        required_regions = set(item["regions"])
        live_regions = {result.region for result in matching if _all_passed(result.checks)}
        if declarations.get(item["id"]) == "unsupported":
            state = "unsupported"
        elif required_regions <= live_regions:
            state = "verified"
        elif matching:
            state = declarations.get(item["id"], "preview")
        else:
            state = "not_tested"
        rows.append({"id": item["id"], "title": item["title"], "status": LABELS[state]})
    return {
        "audience": "internal",
        "publication_status": "not_for_publication",
        "schema_version": 1,
        "rows": rows,
        "diagnostics": diagnostics,
    }


def markdown(matrix: dict) -> str:
    lines = ["# Integration compatibility", "", "| Integration | Validation status |", "| --- | --- |"]
    lines.extend(f"| {row['title']} | {row['status']} |" for row in matrix["rows"])
    lines += ["", "Verified means a named version completed an end-to-end restore and integrity check in every listed region.", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, default=ROOT / "integrations/catalog.yaml")
    parser.add_argument("--declarations", type=Path, default=ROOT / "integrations/status-declarations.yaml")
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    matrix = build(args.catalog, args.declarations, args.results)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "integration-matrix.json").write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n")
    (args.output_dir / "integration-matrix.md").write_text(markdown(matrix))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
