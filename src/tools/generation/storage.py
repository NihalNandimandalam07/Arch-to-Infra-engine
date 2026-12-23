"""Storage tool: s3_bucket -> storage-s3."""

from __future__ import annotations

from typing import Any

from .common import (
    GenerationResult,
    IRView,
    alb_log_prefix,
    ref_bucket_name,
    ref_kms_arn,
    s3_log_prefix,
)


def generate_storage(view: IRView) -> GenerationResult:
    result = GenerationResult("storage")
    logs_bucket = view.logs_bucket()
    for bucket in view.of_type("s3_bucket"):
        rid = bucket["id"]
        if rid == logs_bucket:
            _log_bucket(view, result, rid)
        else:
            _bucket(view, result, rid, logs_bucket)
    return result


def _bucket(view: IRView, result: GenerationResult, rid: str, logs_bucket: str | None) -> None:
    props = view.props(rid)
    purpose = props.get("purpose")
    if purpose is None:
        purpose = "application_data"
        result.decide(rid, f"purpose not given: {purpose}")
    elif purpose == "logs":
        # Only one bucket receives logs; another 'logs' bucket is a plain encrypted bucket.
        result.problem(
            "warning",
            rid,
            f"more than one logs bucket: AWS log delivery goes to {logs_bucket} only",
        )

    bucket: dict[str, Any] = {
        "name": view.name("s3_bucket", rid),
        "ir_resource_id": rid,
        "purpose": purpose,
    }
    if props.get("versioning") is False:
        result.decide(rid, "versioning kept on: the standard allows it off only for log buckets")

    keys = view.keys_encrypting(rid)
    if not keys:
        result.problem("blocking", rid, "no KMS key encrypts the bucket")

    inputs: dict[str, Any] = {
        "bucket": bucket,
        "kms_key_arn": ref_kms_arn(view, keys[0]) if keys else None,
        "tags": view.tags(),
    }
    if logs_bucket:
        inputs["access_logging"] = {
            "target_bucket": ref_bucket_name(view, logs_bucket),
            "target_prefix": s3_log_prefix(view, rid),
        }
    else:
        result.problem("warning", rid, "no logs bucket: the bucket's access is not logged")
    view.call(result, rid, "storage-s3", inputs, [rid])


def _log_bucket(view: IRView, result: GenerationResult, rid: str) -> None:
    """The bucket AWS delivers ALB access logs and S3 server access logs to."""
    props = view.props(rid)
    others = [b["id"] for b in view.of_type("s3_bucket") if b["id"] != rid]
    bucket: dict[str, Any] = {
        "name": view.name("s3_bucket", rid),
        "ir_resource_id": rid,
        "purpose": "logs",
    }
    if props.get("versioning") is False:
        bucket["versioning"] = False

    if view.keys_encrypting(rid):
        result.problem(
            "warning", rid, "AWS log delivery needs SSE-S3: the KMS key on this bucket is not used"
        )
    result.decide(rid, "keeps logs 365 days and old versions 30 days")
    inputs = {
        "bucket": bucket,
        "log_delivery": {
            "alb_prefixes": [alb_log_prefix(view, a["id"]) for a in view.of_type("alb")],
            "s3_access_log_prefixes": ["s3"] if others else [],
        },
        "retention": {
            "current_version_expiration_days": 365,
            "noncurrent_version_expiration_days": 30,
        },
        "tags": view.tags(),
    }
    view.call(result, rid, "storage-s3", inputs, [rid])
