"""Safety gates and bounded service-limit probes."""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests
from botocore.exceptions import ClientError

from lib.integration_runner import require_exact_run_prefix


@dataclass
class Budget:
    max_requests: int
    max_bytes: int
    max_cost_usd: float
    requests: int = 0
    bytes: int = 0
    estimated_cost_usd: float = 0.0
    reserve_cleanup_requests: int = 5
    reserve_cleanup_cost_usd: float = 0.000025

    def consume(self, *, requests: int = 1, bytes: int = 0, cost_usd: float = 0.000005, cleanup: bool = False) -> None:
        request_ceiling = self.max_requests if cleanup else self.max_requests - self.reserve_cleanup_requests
        cost_ceiling = self.max_cost_usd if cleanup else self.max_cost_usd - self.reserve_cleanup_cost_usd
        if (
            self.requests + requests > request_ceiling
            or self.bytes + bytes > self.max_bytes
            or self.estimated_cost_usd + cost_usd > cost_ceiling + 1e-12
        ):
            raise RuntimeError("BudgetExceeded")
        self.requests += requests
        self.bytes += bytes
        self.estimated_cost_usd += cost_usd


def _check(op: str, state: str, code: str) -> dict:
    return {"op": op, "state": state, "error_code": code}


def dry_run_checks() -> list[dict]:
    return [
        _check("object_key_bytes", "not_tested", "DryRun"),
        _check("user_metadata_bytes", "not_tested", "DryRun"),
        _check("multipart_minimum_part", "not_tested", "DryRun"),
        _check("presigned_expiry", "not_tested", "DryRun"),
        _check("bulk_delete_keys", "not_tested", "ExistingEvidenceRequired"),
        _check("maximum_object_size", "not_tested", "CostlyBoundary"),
        _check("maximum_multipart_parts", "not_tested", "CostlyBoundary"),
        _check("account_quotas", "not_tested", "ProviderSpecific"),
    ]


def _call(budget: Budget, function, *, bytes: int = 0, cleanup: bool = False):
    budget.consume(bytes=bytes, cleanup=cleanup)
    return function()


def probe_presigned_expiry(client, bucket: str, key: str, budget: Budget) -> dict:
    """Confirm an expired presigned GET is rejected.

    A 60 s control URL must return 200 first; otherwise a 403 on the 1 s URL
    could come from credentials or policy rather than expiry.
    """
    session = requests.Session()
    session.trust_env = False
    control_url = client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=60)
    budget.consume()
    control = session.get(control_url, timeout=10)
    if control.status_code != 200:
        return _check("presigned_expiry", "error", "ControlFetchFailed")
    url = client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=1)
    time.sleep(2)
    budget.consume()
    response = session.get(url, timeout=10)
    rejected = response.status_code in {400, 401, 403}
    return _check("presigned_expiry", "passed" if rejected else "failed", "ExpiredRejected" if rejected else "ExpiredAccepted")


def run_bounded_probes(client, bucket: str, prefix: str, run_id: str, budget: Budget) -> list[dict]:
    require_exact_run_prefix(prefix, run_id)
    entries: list[dict] = []
    cleanup_keys: set[str] = set()
    upload_id = None
    multipart_key = prefix + "multipart-minimum-part"
    try:
        key = prefix + ("k" * (1024 - len(prefix.encode("utf-8"))))
        _call(budget, lambda: client.put_object(Bucket=bucket, Key=key, Body=b"k"), bytes=1)
        cleanup_keys.add(key)
        entries.append(_check("object_key_bytes", "passed", "Observed1024Bytes"))

        metadata_key = prefix + "metadata"
        metadata = {"probe": "m" * 2000}
        _call(budget, lambda: client.put_object(Bucket=bucket, Key=metadata_key, Body=b"m", Metadata=metadata), bytes=2001)
        cleanup_keys.add(metadata_key)
        entries.append(_check("user_metadata_bytes", "passed", "ObservedBoundedMetadata"))

        response = _call(budget, lambda: client.create_multipart_upload(Bucket=bucket, Key=multipart_key))
        upload_id = response["UploadId"]
        tiny = _call(budget, lambda: client.upload_part(Bucket=bucket, Key=multipart_key, UploadId=upload_id, PartNumber=1, Body=b"x"), bytes=1)
        final_body = b"z" * (5 * 1024 * 1024)
        final = _call(budget, lambda: client.upload_part(Bucket=bucket, Key=multipart_key, UploadId=upload_id, PartNumber=2, Body=final_body), bytes=len(final_body))
        try:
            _call(budget, lambda: client.complete_multipart_upload(
                Bucket=bucket, Key=multipart_key, UploadId=upload_id,
                MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": tiny["ETag"]}, {"PartNumber": 2, "ETag": final["ETag"]}]},
            ))
            entries.append(_check("multipart_minimum_part", "failed", "UndersizedNonfinalPartAccepted"))
            cleanup_keys.add(multipart_key)
            upload_id = None
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code == "EntityTooSmall":
                entries.append(_check("multipart_minimum_part", "passed", "UndersizedNonfinalPartRejected"))
            else:
                entries.append(_check("multipart_minimum_part", "error", code or type(exc).__name__))
        except Exception as exc:
            entries.append(_check("multipart_minimum_part", "error", type(exc).__name__))

        expiry_key = prefix + "presigned-expiry"
        _call(budget, lambda: client.put_object(Bucket=bucket, Key=expiry_key, Body=b"expiry"), bytes=6)
        cleanup_keys.add(expiry_key)
        entries.append(probe_presigned_expiry(client, bucket, expiry_key, budget))
    except RuntimeError as exc:
        entries.append(_check("budget", "error", str(exc)))
    except Exception as exc:
        entries.append(_check("probe_harness", "error", type(exc).__name__))
    finally:
        if upload_id:
            try:
                _call(budget, lambda: client.abort_multipart_upload(Bucket=bucket, Key=multipart_key, UploadId=upload_id), cleanup=True)
                entries.append(_check("cleanup_abort_multipart", "passed", "OK"))
            except Exception as exc:
                entries.append(_check("cleanup_abort_multipart", "failed", type(exc).__name__))
        try:
            paginator = client.get_paginator("list_objects_v2")
            listed = []
            budget.consume(cleanup=True)
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                listed.extend(item["Key"] for item in page.get("Contents", []) if item["Key"].startswith(prefix))
            # The exact run prefix is the deletion boundary; never accept a broader prefix.
            require_exact_run_prefix(prefix, run_id)
            for start in range(0, len(listed), 1000):
                keys = [{"Key": key} for key in listed[start:start + 1000]]
                if keys:
                    _call(budget, lambda keys=keys: client.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True}), cleanup=True)
            entries.append(_check("cleanup_exact_prefix", "passed", "OK"))
        except Exception as exc:
            entries.append(_check("cleanup_exact_prefix", "failed", type(exc).__name__))
    entries.extend([
        _check("bulk_delete_keys", "not_tested", "ReuseExisting1000KeyEvidence"),
        _check("maximum_object_size", "not_tested", "CostlyBoundary"),
        _check("maximum_multipart_parts", "not_tested", "CostlyBoundary"),
        _check("account_quotas", "not_tested", "ProviderSpecific"),
    ])
    return entries
