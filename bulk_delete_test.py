"""
Bulk delete test: verify that a given S3-compatible provider implements the
DeleteObjects (multi-object delete) S3 API.

The script uses an existing bucket, uploads N small objects with random keys
and random content, then removes all of them with a single DeleteObjects call.

Checks performed, each logged as its own operation:

  upload_objects          all N objects are stored (PutObject, run concurrently)
  delete_objects_call     one DeleteObjects call for all N keys returns 2xx
  delete_objects_response the response reports every key in Deleted and no
                          entry in Errors (a provider can answer 200 while
                          rejecting individual keys)
  verify_prefix_empty     ListObjectsV2 under the test prefix returns nothing
  cleanup_delete          best-effort per-key DeleteObject for survivors

boto3 >= 1.36 signs DeleteObjects with x-amz-checksum-crc32 by default. Some
providers reject the checksum with MissingContentMD5, InvalidRequest or
MalformedXML, which looks like a missing DeleteObjects implementation. When the
first call fails, the script retries once with checksums downgraded to
`when_required` (Content-MD5 only) and reports which mode the provider accepts.

Usage:
  python bulk_delete_test.py --provider aurora
  python bulk_delete_test.py --provider aurora --bucket my-bucket --count 100
  python bulk_delete_test.py --provider aurora --count 10 --size 1024

Env (loaded from <provider>/.env via client.py):
  S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY, S3_ENDPOINT, S3_BUCKET
"""
import argparse
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from botocore.client import Config

from lib.client import resolve_provider, get_s3_client
from lib.logger import Logger

DEFAULT_COUNT = 100
DEFAULT_OBJECT_SIZE = 256
DEFAULT_KEY_PREFIX = "bulk-delete-test/"
UPLOAD_WORKERS = 8

# Error codes that mean "the provider does not implement DeleteObjects".
UNSUPPORTED_ERROR_CODES = {"NotImplemented", "MethodNotAllowed", "NotSupported"}
# Error codes that usually mean the request checksum was rejected rather than
# the operation being absent.
CHECKSUM_ERROR_CODES = {"MissingContentMD5", "InvalidRequest", "InvalidDigest",
                        "MalformedXML", "SignatureDoesNotMatch", "XAmzContentSHA256Mismatch"}


def main():
    parser = argparse.ArgumentParser(
        description="Verify DeleteObjects (bulk delete) support of an S3-compatible provider",
    )
    parser.add_argument("--provider", required=True, help="Provider name (e.g. aurora, akave)")
    parser.add_argument("--bucket", default=None, help="Bucket (default: S3_BUCKET from .env)")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT,
                        help=f"Number of objects to upload and delete (default: {DEFAULT_COUNT})")
    parser.add_argument("--size", type=int, default=DEFAULT_OBJECT_SIZE,
                        help=f"Object size in bytes (default: {DEFAULT_OBJECT_SIZE})")
    parser.add_argument("--key-prefix", default=DEFAULT_KEY_PREFIX,
                        help=f"Prefix for the random test keys (default: {DEFAULT_KEY_PREFIX})")
    args = parser.parse_args()

    if args.count < 1 or args.count > 1000:
        print("ERROR: --count must be between 1 and 1000 (DeleteObjects allows 1000 keys per call).",
              file=sys.stderr)
        sys.exit(1)

    provider_dir = resolve_provider(args.provider)
    log = Logger("bulk_delete", provider_dir)
    s3 = get_s3_client()
    bucket = args.bucket or os.environ["S3_BUCKET"]
    prefix = f"{args.key_prefix.rstrip('/')}/{uuid.uuid4()}/"

    keys = [f"{prefix}{uuid.uuid4().hex}.bin" for _ in range(args.count)]
    uploaded = upload_objects(s3, bucket, keys, args.size, log)

    if not uploaded:
        verdict = "INCONCLUSIVE — no test object could be uploaded"
        checksum_mode = "n/a"
    else:
        result = delete_objects(s3, bucket, uploaded, log)
        verdict = result["verdict"]
        checksum_mode = result["checksum_mode"]
        survivors = verify_prefix_empty(s3, bucket, prefix, log)
        cleanup(s3, bucket, survivors, log)

    extra = [
        "TEST RUN",
        f"  Provider          : {args.provider}",
        f"  Endpoint          : {os.environ.get('S3_ENDPOINT', '(default)')}",
        f"  Bucket            : {bucket}",
        f"  Key prefix        : {prefix}",
        f"  Objects uploaded  : {len(uploaded)} of {args.count} ({args.size} bytes each)",
        f"  Checksum mode     : {checksum_mode}",
        "",
        f"BULK DELETE (DeleteObjects) : {verdict}",
    ]
    log.write_report("Bulk Delete (DeleteObjects) Test", extra_lines=extra)


# ── Test steps ─────────────────────────────────────────────────────────

def upload_objects(s3, bucket: str, keys: list[str], size: int, log: Logger) -> list[str]:
    """Upload one random-content object per key. Returns the keys that were stored."""
    print(f"Uploading {len(keys)} object(s) of {size} bytes to s3://{bucket}/...\n")
    t0 = time.monotonic()
    uploaded: list[str] = []

    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as executor:
        futures = {executor.submit(_upload_one, bucket, key, size): key for key in keys}
        for future in as_completed(futures):
            key = futures[future]
            try:
                future.result()
                uploaded.append(key)
            except Exception as e:
                log.error("upload_object", e, bucket=bucket, key=key, size=size)

    elapsed = round(time.monotonic() - t0, 2)
    if len(uploaded) == len(keys):
        log.success("upload_objects", bucket=bucket, count=len(uploaded),
                    object_size=size, elapsed_s=elapsed)
    else:
        log.error_raw("upload_objects", bucket=bucket,
                      error_code="IncompleteUpload",
                      error_message=f"only {len(uploaded)} of {len(keys)} object(s) stored",
                      count=len(uploaded), expected=len(keys), elapsed_s=elapsed)
    return sorted(uploaded)


def _upload_one(bucket: str, key: str, size: int):
    """Runs in a worker thread — boto3 clients are not thread-safe."""
    get_s3_client().put_object(Bucket=bucket, Key=key, Body=os.urandom(size))


def delete_objects(s3, bucket: str, keys: list[str], log: Logger) -> dict:
    """Remove all keys with a single DeleteObjects call and grade the outcome."""
    print(f"\nDeleting {len(keys)} object(s) with one DeleteObjects call...\n")

    attempt = _try_delete_objects(s3, bucket, keys, log, "default")
    if attempt["exception"] is None:
        return {"verdict": _grade_response(attempt["response"], keys, bucket, log),
                "checksum_mode": "default (boto3 adds x-amz-checksum-crc32)"}

    code = _error_code(attempt["exception"])
    if code in UNSUPPORTED_ERROR_CODES or attempt["status_code"] == 501:
        return {"verdict": f"NOT SUPPORTED — provider returned {code}",
                "checksum_mode": "default (boto3 adds x-amz-checksum-crc32)"}
    if code not in CHECKSUM_ERROR_CODES:
        return {"verdict": f"FAILED — {code}", "checksum_mode": "default"}

    # The failure looks like checksum negotiation, not a missing operation.
    print(f"\n{code} — retrying with request checksums set to when_required...\n")
    legacy_s3 = _get_legacy_checksum_client()
    retry = _try_delete_objects(legacy_s3, bucket, keys, log, "when_required")
    if retry["exception"] is None:
        return {
            "verdict": f"SUPPORTED, with caveat — the default boto3 request "
                       f"(x-amz-checksum-crc32) is rejected with {code}; "
                       f"the same call succeeds with Content-MD5 only",
            "checksum_mode": "when_required (Content-MD5 only)",
        }
    retry_code = _error_code(retry["exception"])
    return {"verdict": f"FAILED — {code} with CRC32 checksum, {retry_code} without it",
            "checksum_mode": "both default and when_required rejected"}


def _try_delete_objects(s3, bucket: str, keys: list[str], log: Logger, mode: str) -> dict:
    """One DeleteObjects call. Returns the response or the exception it raised."""
    payload = {"Objects": [{"Key": key} for key in keys], "Quiet": False}
    t0 = time.monotonic()
    try:
        resp = s3.delete_objects(Bucket=bucket, Delete=payload)
        elapsed = round(time.monotonic() - t0, 3)
        log.success("delete_objects_call", bucket=bucket, key_count=len(keys),
                    checksum_mode=mode, elapsed_s=elapsed,
                    status_code=resp.get("ResponseMetadata", {}).get("HTTPStatusCode"))
        return {"response": resp, "exception": None, "status_code": None}
    except Exception as e:
        log.error("delete_objects_call", e, bucket=bucket, key_count=len(keys),
                  checksum_mode=mode, elapsed_s=round(time.monotonic() - t0, 3))
        return {"response": None, "exception": e, "status_code": _status_code(e)}


def _grade_response(resp: dict, keys: list[str], bucket: str, log: Logger) -> str:
    """A 2xx DeleteObjects can still report per-key failures — check the body."""
    deleted = sorted(
        entry.get("Key")
        for entry in resp.get("Deleted", [])
        if entry.get("Key")
    )
    errors = resp.get("Errors", [])
    missing = sorted(set(keys) - set(deleted))

    if errors or missing:
        log.error_raw("delete_objects_response", bucket=bucket,
                      error_code="IncompleteDelete",
                      error_message=f"{len(deleted)} of {len(keys)} key(s) reported deleted, "
                                    f"{len(errors)} error entry(ies)",
                      deleted_count=len(deleted), expected=len(keys),
                      errors=errors, missing_keys=missing[:10])
        if not deleted and errors:
            first = errors[0]
            return (f"REJECTED PER KEY — {len(errors)} error(s), "
                    f"first: {first.get('Code')}: {first.get('Message')}")
        return (f"PARTIAL — {len(deleted)} of {len(keys)} key(s) deleted, "
                f"{len(errors)} error(s), {len(missing)} key(s) unreported")

    log.success("delete_objects_response", bucket=bucket,
                deleted_count=len(deleted), errors_count=0)
    return f"SUPPORTED — all {len(keys)} key(s) deleted in one call"


def verify_prefix_empty(s3, bucket: str, prefix: str, log: Logger) -> list[str]:
    """List the test prefix and return whatever survived the bulk delete."""
    survivors: list[str] = []
    try:
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            survivors.extend(obj["Key"] for obj in page.get("Contents", []))
    except Exception as e:
        log.error("verify_prefix_empty", e, bucket=bucket, prefix=prefix)
        return survivors

    if survivors:
        log.error_raw("verify_prefix_empty", bucket=bucket, prefix=prefix,
                      error_code="ObjectsRemain",
                      error_message=f"{len(survivors)} object(s) still listed after DeleteObjects",
                      remaining_count=len(survivors), remaining_keys=survivors[:10])
    else:
        log.success("verify_prefix_empty", bucket=bucket, prefix=prefix, remaining_count=0)
    return survivors


def cleanup(s3, bucket: str, survivors: list[str], log: Logger):
    """Best-effort per-key removal so a failed run leaves no objects behind."""
    if not survivors:
        return
    print(f"\nCleaning up {len(survivors)} leftover object(s) with per-key DeleteObject...\n")
    failed = 0
    for key in survivors:
        try:
            s3.delete_object(Bucket=bucket, Key=key)
        except Exception as e:
            failed += 1
            log.error("cleanup_delete", e, bucket=bucket, key=key)
    if failed == 0:
        log.success("cleanup_delete", bucket=bucket, deleted_count=len(survivors))
    else:
        log.error_raw(
            "cleanup_delete",
            bucket=bucket,
            error_code="CleanupFailed",
            error_message=f"{failed} of {len(survivors)} DeleteObject call(s) failed",
            failed_count=failed,
            attempted=len(survivors),
        )


# ── Helpers ────────────────────────────────────────────────────────────

def _get_legacy_checksum_client():
    """Client that omits x-amz-checksum-* unless an operation requires it."""
    return get_s3_client(Config(request_checksum_calculation="when_required",
                                response_checksum_validation="when_required"))


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", {}) or {}
    return str(response.get("Error", {}).get("Code") or type(exc).__name__)


def _status_code(exc: Exception):
    response = getattr(exc, "response", {}) or {}
    return response.get("ResponseMetadata", {}).get("HTTPStatusCode")


if __name__ == "__main__":
    sys.exit(main() or 0)
