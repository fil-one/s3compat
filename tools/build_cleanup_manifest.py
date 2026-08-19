#!/usr/bin/env python3
"""Extract sanitized cleanup outcomes from publishable result artifacts."""

import argparse
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    runs = []
    for path in sorted(args.results.rglob("*.json")):
        try:
            data = json.loads(path.read_text())
            if data.get("schema_version") != "1.0.0" or "cleanup" not in data:
                continue
            runs.append({"run_id": data["run"]["run_id"], "suite": data["run"]["suite"], **data["cleanup"]})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"schema_version": 1, "runs": runs}, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
