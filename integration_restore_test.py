#!/usr/bin/env python3
import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from lib.integration_runner import AwsCliAdapter, Boto3Adapter, CommandRunner, RcloneAdapter, ResticAdapter, S5cmdAdapter, delete_exact_prefix, run_lifecycle, validate_runtime_target
from lib.results import write_json_result


def _boto3_client(endpoint: str, region: str):
    import boto3
    from botocore.client import Config
    return boto3.client("s3", endpoint_url=endpoint, region_name=region, config=Config(s3={"addressing_style": "path"}))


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
        runner = CommandRunner(args.timeout)
        endpoint = os.environ.get("S3_ENDPOINT", "")
        region = os.environ.get("S3_REGION") or os.environ.get("AWS_REGION", "us-east-1")
        validate_runtime_target(endpoint, region, args.bucket)
        if args.tool == "rclone":
            rclone_env = {
                "RCLONE_CONFIG_FILONE_TYPE": "s3", "RCLONE_CONFIG_FILONE_PROVIDER": "Other",
                "RCLONE_CONFIG_FILONE_ACCESS_KEY_ID": os.environ.get("AWS_ACCESS_KEY_ID", ""),
                "RCLONE_CONFIG_FILONE_SECRET_ACCESS_KEY": os.environ.get("AWS_SECRET_ACCESS_KEY", ""),
                "RCLONE_CONFIG_FILONE_ENDPOINT": endpoint, "RCLONE_CONFIG_FILONE_REGION": region,
                "RCLONE_CONFIG_FILONE_FORCE_PATH_STYLE": "true",
            }
            adapter = RcloneAdapter(runner, f"filone:{args.bucket}/{prefix}", rclone_env)
        elif args.tool == "restic":
            expected_repository = f"s3:{endpoint}/{args.bucket}/{prefix.rstrip('/')}"
            if not os.environ.get("RESTIC_REPOSITORY"):
                os.environ["RESTIC_REPOSITORY"] = expected_repository
            if os.environ.get("RESTIC_REPOSITORY") != expected_repository:
                raise ValueError("RESTIC_REPOSITORY must target the configured endpoint and exact run prefix")
            client = _boto3_client(endpoint, region)
            adapter = ResticAdapter(runner, lambda: delete_exact_prefix(client, args.bucket, prefix, run_id))
        elif args.tool == "aws-cli":
            adapter = AwsCliAdapter(runner, args.bucket, prefix, endpoint, region)
        elif args.tool == "s5cmd":
            adapter = S5cmdAdapter(runner, args.bucket, prefix, endpoint)
        else:
            adapter = Boto3Adapter(_boto3_client(endpoint, region), args.bucket, prefix)
        entries = run_lifecycle(adapter)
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
