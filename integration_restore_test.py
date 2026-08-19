#!/usr/bin/env python3
import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from lib.integration_runner import AwsCliAdapter, Boto3Adapter, CommandRunner, RcloneAdapter, ResticAdapter, S5cmdAdapter, require_exact_run_prefix, run_lifecycle, validate_runtime_target
from lib.results import write_json_result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tool", choices=("rclone", "restic", "aws-cli", "boto3", "s5cmd"), required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    prefix = f"enterprise-validation/{run_id}/"
    entries: list[dict] = []
    interrupted = False
    try:
        require_exact_run_prefix(prefix, run_id)
        runner = CommandRunner(args.timeout)
        endpoint = os.environ.get("S3_ENDPOINT", "")
        region = os.environ.get("S3_REGION") or os.environ.get("AWS_REGION", "us-east-1")
        validate_runtime_target(endpoint, region, args.bucket)
        if args.tool == "rclone":
            remote_name = os.environ.get("RCLONE_REMOTE", "filone")
            adapter = RcloneAdapter(runner, f"{remote_name}:{args.bucket}/{prefix}")
        elif args.tool == "restic":
            expected_repository = f"s3:{endpoint}/{args.bucket}/{prefix.rstrip('/')}"
            if os.environ.get("RESTIC_REPOSITORY") != expected_repository:
                raise ValueError("RESTIC_REPOSITORY must target the configured endpoint and exact run prefix")
            import boto3
            from botocore.client import Config
            from lib.integration_runner import delete_exact_prefix
            cleanup_client = boto3.client("s3", endpoint_url=endpoint, region_name=region, config=Config(s3={"addressing_style": "path"}))
            adapter = ResticAdapter(runner, lambda: delete_exact_prefix(cleanup_client, args.bucket, prefix, run_id))
        elif args.tool == "aws-cli":
            adapter = AwsCliAdapter(runner, args.bucket, prefix, endpoint, region)
        elif args.tool == "s5cmd":
            adapter = S5cmdAdapter(runner, args.bucket, prefix, endpoint)
        else:
            import boto3
            from botocore.client import Config
            client = boto3.client("s3", endpoint_url=endpoint, region_name=region, config=Config(s3={"addressing_style": "path"}))
            adapter = Boto3Adapter(client, args.bucket, prefix)
        lifecycle = run_lifecycle(adapter)
        entries = lifecycle[0] if isinstance(lifecycle, tuple) else lifecycle
        interrupted = any(entry.get("error_code") == "KeyboardInterrupt" for entry in entries)
    except KeyboardInterrupt:
        interrupted = True
        entries.append({"op": "interruption", "state": "error", "error_code": "KeyboardInterrupt"})
    except Exception as exc:
        entries.append({"op": "harness", "state": "error", "error_code": type(exc).__name__})
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json_result(
        args.output_dir / f"{run_id}_{args.tool}_report.json",
        suite=args.tool,
        run_id=run_id,
        entries=entries,
        interrupted=interrupted,
    )
    return 0 if not interrupted and entries and all(entry["state"] in {"passed", "skipped"} for entry in entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
