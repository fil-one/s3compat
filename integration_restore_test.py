#!/usr/bin/env python3
import argparse
import os
from datetime import datetime
from pathlib import Path

from lib.integration_runner import CommandRunner, RcloneAdapter, ResticAdapter, require_exact_run_prefix, run_lifecycle
from lib.results import write_json_result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tool", choices=("rclone", "restic"), required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    run_id = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    prefix = f"enterprise-validation/{run_id}/"
    require_exact_run_prefix(prefix, run_id)
    runner = CommandRunner(args.timeout)
    if args.tool == "rclone":
        remote_name = os.environ.get("RCLONE_REMOTE", "filone")
        adapter = RcloneAdapter(runner, f"{remote_name}:{args.bucket}/{prefix}")
    else:
        expected_suffix = f"/{args.bucket}/{prefix.rstrip('/')}"
        if not os.environ.get("RESTIC_REPOSITORY", "").endswith(expected_suffix):
            raise SystemExit("RESTIC_REPOSITORY must target the exact run prefix")
        adapter = ResticAdapter(runner)
    entries, _cleanup = run_lifecycle(adapter)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json_result(args.output_dir / f"{run_id}_{args.tool}_report.json", suite=args.tool, run_id=run_id, entries=entries)
    return 0 if entries and all(entry["state"] in {"passed", "skipped"} for entry in entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
