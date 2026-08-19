#!/usr/bin/env python3
"""Run credential-free transport security probes against an S3 endpoint."""

import argparse
from datetime import datetime, timezone
from pathlib import Path

from lib.results import write_json_result
from lib.transport_security import ProbeConfig, run_transport_probes


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    entries: list[dict] = []
    interrupted = False
    try:
        entries = run_transport_probes(ProbeConfig(args.endpoint, args.timeout, args.ca_file))
    except KeyboardInterrupt:
        interrupted = True
        entries.append({"op": "interruption", "state": "error", "error_code": "KeyboardInterrupt"})
    except Exception as exc:
        entries.append({"op": "harness", "state": "error", "error_code": type(exc).__name__})
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json_result(
        args.output_dir / f"{run_id}_transport_security_report.json",
        suite="transport_security", run_id=run_id, entries=entries, interrupted=interrupted,
    )
    return 0 if not interrupted and entries and all(entry["state"] == "passed" for entry in entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
