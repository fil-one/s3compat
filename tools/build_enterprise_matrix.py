#!/usr/bin/env python3
"""Build deterministic internal and customer-readable evidence matrices."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.results import Evidence, load_evidence, parse_time  # noqa: E402


STATE_PRIORITY = {
    "failed": 0, "error": 1, "skipped": 2, "not_tested": 3, "stale": 4, "tested": 5,
}
CUSTOMER_LABELS = {
    "tested": "Tested", "failed": "Failed", "error": "Error", "skipped": "Skipped",
    "not_tested": "Not tested", "stale": "Stale", "unsupported": "Unsupported",
}
# Capabilities the product documents as supported but the harness has no evidence adapter for yet.
PENDING_EVIDENCE_LABEL = "Documented as supported; harness evidence pending"


def _load_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"unsupported manifest schema: {path}")
    return data


def _region_status(requirement: dict, region: str, evidence: list[Evidence], as_of: datetime) -> dict:
    tests = requirement["required_tests"]
    candidates = [item for item in evidence if item.region == region and all(test in item.checks for test in tests)]
    if not candidates:
        return {"region": region, "status": "not_tested", "evidence": None}
    item = max(candidates, key=lambda candidate: (candidate.finished_at, candidate.path))
    if item.finished_at > as_of:
        return {"region": region, "status": "error", "evidence": item.path}
    states = [item.checks[test] for test in tests]
    if "failed" in states:
        status = "failed"
    elif "error" in states:
        status = "error"
    elif "skipped" in states:
        status = "skipped"
    elif "not_tested" in states:
        status = "not_tested"
    elif as_of - item.finished_at > timedelta(days=requirement["max_evidence_age_days"]):
        status = "stale"
    else:
        status = "tested"
    return {"region": region, "status": status, "evidence": item.path}


def build_matrix(*, results: Path, requirements: Path, targets: Path, declarations: Path, as_of: datetime) -> dict:
    requirements_data = _load_yaml(requirements)
    targets_data = _load_yaml(targets)
    declarations_data = _load_yaml(declarations)
    target_ids = {target["id"] for target in targets_data["targets"]}
    declarations_by_id = {item["capability"]: item for item in declarations_data["declarations"]}
    evidence, diagnostics = load_evidence(results)
    rows = []
    for requirement in sorted(requirements_data["capabilities"], key=lambda item: item["id"]):
        if requirement["target"] not in target_ids:
            raise ValueError(f"unknown target {requirement['target']}")
        declaration = declarations_by_id.get(requirement["id"], {"status": "unknown"})
        if declaration["status"] == "unsupported":
            regions = [{"region": region, "status": "unsupported", "evidence": None}
                       for region in requirement["required_regions"]]
            status = "unsupported"
        else:
            regions = [_region_status(requirement, region, evidence, as_of)
                       for region in requirement["required_regions"]]
            status = min((item["status"] for item in regions), key=lambda value: STATE_PRIORITY[value])
        rows.append({
            "capability": requirement["id"], "title": requirement["title"],
            "target": requirement["target"],
            "requirement_level": requirement["requirement_level"],
            "support_declaration": declaration["status"], "status": status, "regions": regions,
        })
    return {
        "schema_version": 1,
        "audience": "internal",
        "publication_status": "not_for_publication",
        "as_of": as_of.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "rows": rows,
        "diagnostics": diagnostics,
    }


def render_markdown(matrix: dict) -> str:
    lines = [
        "# Enterprise compatibility matrix", "",
        f"Evidence evaluated as of {matrix['as_of']}.", "",
        "| Capability | Requirement | Status | Regional evidence |", "| --- | --- | --- | --- |",
    ]
    for row in matrix["rows"]:
        if row["support_declaration"] == "unknown" and row["status"] == "not_tested":
            regions = "; ".join(f"{item['region']}: Pending" for item in row["regions"])
            lines.append(f"| {row['title']} | {row['requirement_level'].title()} | {PENDING_EVIDENCE_LABEL} | {regions} |")
            continue
        regions = "; ".join(f"{item['region']}: {CUSTOMER_LABELS[item['status']]}" for item in row["regions"])
        lines.append(f"| {row['title']} | {row['requirement_level'].title()} | {CUSTOMER_LABELS[row['status']]} | {regions} |")
    lines += ["", '"Tested" requires complete, schema-valid, current evidence in every required region.', ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--requirements", type=Path, required=True)
    parser.add_argument("--targets", type=Path, required=True)
    parser.add_argument("--declarations", type=Path, default=ROOT / "enterprise/support-declarations.yaml")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--as-of", required=True)
    args = parser.parse_args()
    matrix = build_matrix(
        results=args.results, requirements=args.requirements, targets=args.targets,
        declarations=args.declarations, as_of=parse_time(args.as_of),
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "enterprise-matrix.json").write_text(
        json.dumps(matrix, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (args.output_dir / "enterprise-matrix.md").write_text(render_markdown(matrix), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
