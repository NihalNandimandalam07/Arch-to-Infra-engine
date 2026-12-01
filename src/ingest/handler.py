"""Ingest Lambda (DESIGN.md §4): called by Step Functions when a diagram is uploaded.

Input (built by the state machine's Prepare state from the S3 "Object Created" event):
  {"job_id", "execution_arn", "s3": <event detail: bucket.name, object.key, object.version-id>}

Steps:
  1. Claim the job: CREATED and not yet claimed by another execution (or claimed by this one,
     so Step Functions retries are safe). Duplicate events for the same job are IGNORED.
  2. Read exactly the uploaded object version; check its size.
  3. SHA-256 of the original bytes.
  4. Detect the real type and normalise to a PNG (preprocess.py).
  5. Write jobs/<id>/input/normalized.png and jobs/<id>/input/ingest.json.
  6. Mark the job INGESTED.

Returns {"status": "INGESTED" | "IGNORED" | "FAILED", ...}. An unacceptable file is not an
error: the job is marked FAILED with a reason code and the workflow ends cleanly. Anything
unexpected raises, and the state machine records it.
"""

import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from functools import cache
from typing import Any

import boto3
from botocore.exceptions import ClientError

from ingest.preprocess import Normalized, Rejected, normalize

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@cache
def _table():
    return boto3.resource("dynamodb").Table(_env("JOBS_TABLE"))


@cache
def _s3():
    return boto3.client("s3")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}))


def _is_conditional_failure(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


# --- job state transitions ------------------------------------------------------------------


def _claim(job_id: str, execution_arn: str) -> bool:
    try:
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET execution_arn = :me, updated_at = :now",
            ConditionExpression=(
                "attribute_exists(job_id) AND #s = :created"
                " AND (attribute_not_exists(execution_arn) OR execution_arn = :me)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":me": execution_arn, ":created": "CREATED", ":now": _now()},
        )
        return True
    except ClientError as exc:
        if _is_conditional_failure(exc):
            return False
        raise


def _finish(job_id: str, execution_arn: str, status: str, field: str, value: dict) -> None:
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression=f"SET #s = :status, {field} = :value, updated_at = :now",
        ConditionExpression="execution_arn = :me AND #s = :created",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":status": status,
            ":value": value,
            ":me": execution_arn,
            ":created": "CREATED",
            ":now": _now(),
        },
    )


# --- handler --------------------------------------------------------------------------------


UPLOAD_KEY = re.compile(r"^jobs/(?P<job_id>[A-Za-z0-9_-]{8,64})/input/diagram\.(png|jpg|pdf)$")


def _parse(event: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Return (job_id, bucket, key, version_id, execution_arn). Raises on a malformed event."""
    s3 = event["s3"]
    bucket, key = s3["bucket"]["name"], s3["object"]["key"]
    version_id = s3["object"]["version-id"]  # the bucket is versioned, so this is always set
    match = UPLOAD_KEY.fullmatch(key)
    if match is None or match["job_id"] != event["job_id"]:
        raise ValueError(f"unexpected upload key {key!r}")
    return event["job_id"], bucket, key, version_id, event["execution_arn"]


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    job_id, bucket, key, version_id, execution_arn = _parse(event)

    if not _claim(job_id, execution_arn):
        _log("ingest_ignored", job_id=job_id, key=key, execution_arn=execution_arn)
        return {"status": "IGNORED", "job_id": job_id, "reason": "job missing or already claimed"}

    try:
        result = _ingest(job_id, bucket, key, version_id)
    except Rejected as exc:
        failure = {"code": exc.code, "message": exc.message, "stage": "ingest"}
        _finish(job_id, execution_arn, "FAILED", "failure", failure)
        _log("ingest_rejected", job_id=job_id, **failure)
        return {"status": "FAILED", "job_id": job_id, "failure": failure}

    _finish(job_id, execution_arn, "INGESTED", "ingest", result)
    _log("ingest_completed", job_id=job_id, sha256=result["sha256"])
    return {"status": "INGESTED", "job_id": job_id, "ingest": result}


def _ingest(job_id: str, bucket: str, key: str, version_id: str) -> dict[str, Any]:
    max_bytes = int(_env("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
    head = _s3().head_object(Bucket=bucket, Key=key, VersionId=version_id)
    size = head["ContentLength"]
    if size > max_bytes:  # also enforced by the upload form; checked again before reading
        raise Rejected("file_too_large", f"file is {size} bytes; the limit is {max_bytes}")

    data = _s3().get_object(Bucket=bucket, Key=key, VersionId=version_id)["Body"].read()
    sha256 = hashlib.sha256(data).hexdigest()

    norm: Normalized = normalize(data, int(_env("MAX_LONG_EDGE", "1568")))

    prefix = f"jobs/{job_id}/input"
    normalized_key = f"{prefix}/normalized.png"
    put = _s3().put_object(
        Bucket=bucket,
        Key=normalized_key,
        Body=norm.png,
        ContentType="image/png",
        ChecksumAlgorithm="SHA256",
    )

    result = {
        "source_key": key,
        "source_version_id": version_id,
        "sha256": sha256,
        "size_bytes": size,
        "media_type": norm.media_type,
        "page_count": norm.page_count,
        "normalized_key": normalized_key,
        "normalized_version_id": put.get("VersionId"),
        "normalized_sha256": hashlib.sha256(norm.png).hexdigest(),
        "width": norm.width,
        "height": norm.height,
        "ingested_at": _now(),
    }
    result = {k: v for k, v in result.items() if v is not None}  # DynamoDB: omit empty values

    _s3().put_object(
        Bucket=bucket,
        Key=f"{prefix}/ingest.json",
        Body=json.dumps(result, indent=2).encode(),
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )
    return result
