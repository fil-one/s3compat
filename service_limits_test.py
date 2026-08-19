#!/usr/bin/env python3
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import boto3
import yaml
from botocore.client import Config

from lib.results import write_json_result
from lib.service_limits import Budget, dry_run_checks, run_bounded_probes
from lib.integration_runner import validate_runtime_target


ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-destructive", action="store_true")
    parser.add_argument("--ack-disposable-credentials", action="store_true")
    parser.add_argument("--bucket")
    parser.add_argument("--run-prefix")
    parser.add_argument("--max-requests", type=int, default=50)
    parser.add_argument("--max-bytes", type=int, default=20 * 1024 * 1024)
    parser.add_argument("--max-cost-usd", type=float, default=0.01)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    entries: list[dict] = []
    interrupted = False
    try:
        if args.dry_run:
            entries = dry_run_checks()
        else:
            if not (args.allow_destructive and args.ack_disposable_credentials and args.bucket):
                parser.error("live probes require --allow-destructive, --ack-disposable-credentials, and --bucket")
            if args.max_requests < 6 or args.max_bytes < 1 or not 0.00003 <= args.max_cost_usd <= 1:
                parser.error("live probe ceilings must reserve cleanup and remain positive")
            prefix = args.run_prefix or f"enterprise-validation/{run_id}/"
            endpoint = os.environ.get("S3_ENDPOINT", "")
            region = os.environ.get("S3_REGION") or os.environ.get("AWS_REGION", "us-east-1")
            validate_runtime_target(endpoint, region, args.bucket)
            client = boto3.client(
                "s3", endpoint_url=endpoint,
                region_name=region,
                config=Config(s3={"addressing_style": "path"}),
            )
            entries = run_bounded_probes(
                client,
                args.bucket,
                prefix,
                run_id,
                Budget(args.max_requests, args.max_bytes, args.max_cost_usd),
            )
    except KeyboardInterrupt:
        interrupted = True
        entries.append({"op": "interruption", "state": "error", "error_code": "KeyboardInterrupt"})
    except Exception as exc:
        entries.append({"op": "harness", "state": "error", "error_code": type(exc).__name__})
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_json_result(
        args.output_dir / f"{run_id}_service_limits_report.json",
        suite="service_limits",
        run_id=run_id,
        entries=entries,
        interrupted=interrupted,
    )
    manifest = yaml.safe_load((ROOT / "enterprise/service-limits.yaml").read_text())
    internal = {
        "audience": "internal",
        "publication_status": "not_for_publication",
        "provider": args.provider,
        **manifest,
    }
    (args.output_dir / "service-limits-internal.json").write_text(json.dumps(internal, indent=2, sort_keys=True) + "\n")
    return 0 if not interrupted and all(entry["state"] != "error" for entry in entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
