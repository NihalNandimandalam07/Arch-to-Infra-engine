"""Intake API: create jobs and read their status (DESIGN.md §5).

Routes (API Gateway REST, Lambda proxy integration, IAM auth):
  POST /jobs        {filename, deployment} -> 201 {job_id, status, upload: {url, fields, ...}}
  GET  /jobs/{id}   -> 200 job summary | 404

The diagram is not sent through the API. POST /jobs returns a presigned S3 POST that only
accepts one key (jobs/<job_id>/input/diagram.<ext>) and at most MAX_UPLOAD_BYTES, so the size
limit is enforced by S3 itself.
"""

import base64
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from botocore.config import Config
from jsonschema import Draft202012Validator, FormatChecker

from ir import load_schema

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "pdf": "application/pdf",
}
MAX_BODY_BYTES = 64 * 1024
JOB_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"


# --- configuration and AWS clients (created lazily so tests can set env vars first) ----------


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
    # SigV4 + regional endpoint: presigned requests for KMS-encrypted buckets require SigV4.
    return boto3.client(
        "s3",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


# --- request validation ---------------------------------------------------------------------


@cache
def _request_validator() -> Draft202012Validator:
    """POST /jobs body. `deployment` reuses the IR schema's definition, so they can't drift."""
    ir_schema = load_schema()
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": ir_schema["$defs"],
        "type": "object",
        "additionalProperties": False,
        "required": ["filename", "deployment"],
        "properties": {
            "filename": {
                "type": "string",
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,199}$",
            },
            "deployment": {"$ref": "#/$defs/deployment"},
        },
    }
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _validation_errors(body: Any) -> list[dict[str, str]]:
    errors = [
        {"path": "/" + "/".join(str(p) for p in e.absolute_path), "message": e.message}
        for e in sorted(_request_validator().iter_errors(body), key=lambda e: list(e.path))
    ]
    if not errors and _extension(body["filename"]) not in MEDIA_TYPES:
        allowed = ", ".join(sorted(MEDIA_TYPES))
        errors.append({"path": "/filename", "message": f"file type must be one of: {allowed}"})
    return errors


def _extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


# --- responses ------------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):  # DynamoDB returns numbers as Decimal
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body, default=_json_default),
    }


def _error(status: int, code: str, message: str, details: list | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"error": code, "message": message}
    if details:
        body["details"] = details
    return _response(status, body)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- routes ---------------------------------------------------------------------------------


def create_job(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", errors="replace")
    if len(raw.encode("utf-8")) > MAX_BODY_BYTES:
        return _error(413, "body_too_large", f"request body must be at most {MAX_BODY_BYTES} bytes")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return _error(400, "invalid_json", "request body must be valid JSON")

    errors = _validation_errors(body)
    if errors:
        return _error(400, "invalid_request", "request body failed validation", errors)

    ext = _extension(body["filename"])
    ext = "jpg" if ext == "jpeg" else ext
    job_id = uuid.uuid4().hex
    upload_key = f"jobs/{job_id}/input/diagram.{ext}"
    now = _now()
    requester = event.get("requestContext", {}).get("identity", {}).get("userArn") or "unknown"

    item = {
        "job_id": job_id,
        "status": "CREATED",
        "created_at": now,
        "updated_at": now,
        "requester": requester,
        "filename": body["filename"],
        "media_type": MEDIA_TYPES[ext],
        "upload_key": upload_key,
        "deployment": body["deployment"],
        "attempt": 0,
    }
    # The condition guards against a (practically impossible) id collision overwriting a job.
    _table().put_item(Item=item, ConditionExpression="attribute_not_exists(job_id)")

    expires_in = int(_env("UPLOAD_EXPIRES_SECONDS", "900"))
    max_bytes = int(_env("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
    post = _s3().generate_presigned_post(
        Bucket=_env("ARTIFACTS_BUCKET"),
        Key=upload_key,
        Conditions=[["content-length-range", 1, max_bytes]],
        ExpiresIn=expires_in,
    )
    logger.info(json.dumps({"event": "job_created", "job_id": job_id, "requester": requester}))

    return _response(
        201,
        {
            "job_id": job_id,
            "status": "CREATED",
            "upload": {
                "url": post["url"],
                "fields": post["fields"],
                "key": upload_key,
                "max_bytes": max_bytes,
                "expires_in": expires_in,
            },
        },
    )


_PUBLIC_FIELDS = (
    "job_id",
    "status",
    "created_at",
    "updated_at",
    "requester",
    "filename",
    "media_type",
    "deployment",
    "attempt",
    "ingest",  # set by the Ingest step: sha256, detected type, size, normalized image
    "failure",  # set when a job fails: {code, message, stage}
    "evidence",  # per checkpoint: {manifest_key, manifest_version_id, files, recorded_at}
    "extraction",  # set by Extract: IR location and hash, model, counts, token usage
)


def get_job(event: dict[str, Any]) -> dict[str, Any]:
    job_id = (event.get("pathParameters") or {}).get("id", "")
    if not re.fullmatch(JOB_ID_PATTERN, job_id):
        return _error(400, "invalid_job_id", "job id has an invalid format")
    item = _table().get_item(Key={"job_id": job_id}).get("Item")
    if item is None:
        return _error(404, "not_found", f"job {job_id} not found")
    return _response(200, {k: item[k] for k in _PUBLIC_FIELDS if k in item})


ROUTES = {
    ("POST", "/jobs"): create_job,
    ("GET", "/jobs/{id}"): get_job,
}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    route = ROUTES.get((event.get("httpMethod", ""), event.get("resource", "")))
    if route is None:
        return _error(404, "not_found", "no such route")
    try:
        return route(event)
    except Exception:
        # Log the details; never return internals to the caller.
        logger.exception("unhandled error")
        return _error(500, "internal_error", "internal error")
