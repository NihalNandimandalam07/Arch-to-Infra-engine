"""Engine API: create jobs, read them, and review their IR (DESIGN.md §5).

Routes (API Gateway REST, Lambda proxy integration, IAM auth):
  POST /jobs               {filename, deployment} -> 201 {job_id, status, upload: {url, fields}}
  GET  /jobs/{id}          -> 200 job summary | 404
  GET  /jobs/{id}/ir       ?stage=extracted|reviewed -> 200 {ir, open_questions, diagram} | 409
  POST /jobs/{id}/review   {decision, ir?, answers?, notes?, reason?} -> 202 | 400 | 409

The diagram is not sent through the API. POST /jobs returns a presigned S3 POST that only
accepts one key (jobs/<job_id>/input/diagram.<ext>) and at most MAX_UPLOAD_BYTES, so the size
limit is enforced by S3 itself.

A review resumes the waiting workflow. To make sure exactly one review counts, the handler
first claims the job (a conditional write of `review_submission`), then writes the reviewed IR
and the review record to S3, then calls SendTaskSuccess with the task token stored on the job.
If anything after the claim fails, the claim is released so the reviewer can try again.
"""

import base64
import hashlib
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
from botocore.exceptions import ClientError
from jsonschema import Draft202012Validator, FormatChecker

from api.review import prepare_reviewed_ir
from ir import load_schema
from ir.validate import validate_ir

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "pdf": "application/pdf",
}
MAX_BODY_BYTES = 64 * 1024
MAX_REVIEW_BODY_BYTES = 1024 * 1024  # a review carries the whole edited IR
JOB_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
DIAGRAM_LINK_SECONDS = 900
# Task tokens that can no longer be completed: the review window closed or the task ended.
CLOSED_TASK_ERRORS = ("TaskTimedOut", "InvalidToken", "TaskDoesNotExist")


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


@cache
def _sfn():
    return boto3.client("stepfunctions")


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


def _parse_body(event: dict[str, Any], limit: int) -> tuple[Any, dict[str, Any] | None]:
    """Return (parsed JSON body, None) or (None, error response)."""
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", errors="replace")
    if len(raw.encode("utf-8")) > limit:
        return None, _error(413, "body_too_large", f"request body must be at most {limit} bytes")
    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        return None, _error(400, "invalid_json", "request body must be valid JSON")


def _caller(event: dict[str, Any]) -> str:
    return event.get("requestContext", {}).get("identity", {}).get("userArn") or "unknown"


def create_job(event: dict[str, Any]) -> dict[str, Any]:
    body, problem = _parse_body(event, MAX_BODY_BYTES)
    if problem:
        return problem

    errors = _validation_errors(body)
    if errors:
        return _error(400, "invalid_request", "request body failed validation", errors)

    ext = _extension(body["filename"])
    ext = "jpg" if ext == "jpeg" else ext
    job_id = uuid.uuid4().hex
    upload_key = f"jobs/{job_id}/input/diagram.{ext}"
    now = _now()
    requester = _caller(event)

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
    "review_request",  # set by Review IR: requested_at, expires_at, notified_at
    "review",  # set once reviewed: decision, reviewer, reviewed IR and record locations
    "generation",  # set by the agents: status, summary, next steps, attempts, report location
)
# Never returned: review_task_token (resumes the workflow), review_submission (in-flight claim),
# execution_arn (internal), generation_run (the agents' claim), generation.evidence (the file
# list the recorder seals; the sealed manifest is under `evidence`).


def _job_or_error(
    event: dict[str, Any], consistent: bool = False
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    job_id = (event.get("pathParameters") or {}).get("id", "")
    if not re.fullmatch(JOB_ID_PATTERN, job_id):
        return None, _error(400, "invalid_job_id", "job id has an invalid format")
    item = _table().get_item(Key={"job_id": job_id}, ConsistentRead=consistent).get("Item")
    if item is None:
        return None, _error(404, "not_found", f"job {job_id} not found")
    return item, None


def get_job(event: dict[str, Any]) -> dict[str, Any]:
    item, problem = _job_or_error(event)
    if problem:
        return problem
    out = {k: item[k] for k in _PUBLIC_FIELDS if k in item}
    if "generation" in out:
        out["generation"] = {k: v for k, v in out["generation"].items() if k != "evidence"}
    return _response(200, out)


# --- IR and review ----------------------------------------------------------------------------


def _canonical(data: Any) -> bytes:
    return json.dumps(data, indent=2, sort_keys=True).encode()


def _read_exact(key: str, version_id: str | None, sha256: str) -> bytes:
    """Read the exact object version recorded on the job and check its SHA-256."""
    params = {"Bucket": _env("ARTIFACTS_BUCKET"), "Key": key}
    if version_id:
        params["VersionId"] = version_id
    body = _s3().get_object(**params)["Body"].read()
    if hashlib.sha256(body).hexdigest() != sha256:
        raise RuntimeError(f"{key} does not match its recorded sha256")
    return body


def _put_json(key: str, body: bytes) -> dict[str, Any]:
    put = _s3().put_object(
        Bucket=_env("ARTIFACTS_BUCKET"),
        Key=key,
        Body=body,
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )
    out = {
        "key": key,
        "version_id": put.get("VersionId"),
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    return {k: v for k, v in out.items() if v is not None}


def _answered(question: dict[str, Any]) -> bool:
    return bool((question.get("answer") or "").strip())


def get_ir(event: dict[str, Any]) -> dict[str, Any]:
    job, problem = _job_or_error(event)
    if problem:
        return problem
    stage = (event.get("queryStringParameters") or {}).get("stage") or "extracted"
    if stage not in ("extracted", "reviewed"):
        return _error(400, "invalid_stage", "stage must be 'extracted' or 'reviewed'")
    info = job.get("extraction") if stage == "extracted" else job.get("review")
    if not info or not info.get("ir_key"):
        return _error(409, "ir_not_available", f"job is {job['status']}; it has no {stage} IR")

    ir = json.loads(_read_exact(info["ir_key"], info.get("ir_version_id"), info["ir_sha256"]))
    out: dict[str, Any] = {
        "job_id": job["job_id"],
        "status": job["status"],
        "stage": stage,
        "ir_key": info["ir_key"],
        "ir_version_id": info.get("ir_version_id"),
        "ir_sha256": info["ir_sha256"],
        "ir": ir,
        "open_questions": [
            {k: q[k] for k in ("id", "severity", "text", "related_ids") if k in q}
            for q in ir["questions"]
            if not _answered(q)
        ],
    }
    if job.get("review_request"):
        out["review_request"] = job["review_request"]

    # A short-lived link to the image the model read, so the reviewer can compare.
    ingest = job.get("ingest") or {}
    if ingest.get("normalized_key"):
        params = {"Bucket": _env("ARTIFACTS_BUCKET"), "Key": ingest["normalized_key"]}
        if ingest.get("normalized_version_id"):
            params["VersionId"] = ingest["normalized_version_id"]
        out["diagram"] = {
            "url": _s3().generate_presigned_url(
                "get_object", Params=params, ExpiresIn=DIAGRAM_LINK_SECONDS
            ),
            "expires_in": DIAGRAM_LINK_SECONDS,
            "media_type": "image/png",
        }
    return _response(200, out)


REVIEW_REQUEST_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision"],
    "properties": {
        "decision": {"enum": ["accept", "reject"]},
        "ir": {"type": "object"},
        "answers": {
            "type": "object",
            "maxProperties": 500,
            "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,62}$"},
            "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 1000},
        },
        "notes": {"type": "string", "maxLength": 4000},
        "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
    },
    "allOf": [
        {
            "if": {"required": ["decision"], "properties": {"decision": {"const": "accept"}}},
            "then": {"required": ["ir"]},
        },
        {
            "if": {"required": ["decision"], "properties": {"decision": {"const": "reject"}}},
            "then": {"required": ["reason"]},
        },
    ],
}


@cache
def _review_validator() -> Draft202012Validator:
    return Draft202012Validator(REVIEW_REQUEST_SCHEMA)


def _release_claim(job_id: str, claim_id: str) -> None:
    """Undo our claim so the reviewer can try again. Never raises."""
    try:
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="REMOVE review_submission",
            ConditionExpression="review_submission.claim_id = :claim",
            ExpressionAttributeValues={":claim": claim_id},
        )
    except Exception:
        logger.exception("could not release review claim")


def submit_review(event: dict[str, Any]) -> dict[str, Any]:
    body, problem = _parse_body(event, MAX_REVIEW_BODY_BYTES)
    if problem:
        return problem
    errors = [
        {"path": "/" + "/".join(str(p) for p in e.absolute_path), "message": e.message}
        for e in _review_validator().iter_errors(body)
    ]
    if errors:
        return _error(400, "invalid_request", "request body failed validation", errors)

    job, problem = _job_or_error(event, consistent=True)
    if problem:
        return problem
    job_id, status = job["job_id"], job["status"]
    token = job.get("review_task_token")
    if status != "AWAITING_REVIEW" or not token:
        return _error(409, "not_awaiting_review", f"job is {status}; it is not awaiting review")
    if job.get("review_submission"):
        return _error(409, "review_in_progress", "a review for this job is already being recorded")

    reviewer, now = _caller(event), _now()
    decision = "accepted" if body["decision"] == "accept" else "rejected"
    ext = job["extraction"]
    record: dict[str, Any] = {
        "job_id": job_id,
        "decision": decision,
        "reviewed_by": reviewer,
        "reviewed_at": now,
        "extracted_ir": {
            k: v
            for k, v in (
                ("key", ext["ir_key"]),
                ("version_id", ext.get("ir_version_id")),
                ("sha256", ext["ir_sha256"]),
            )
            if v is not None
        },
    }
    if body.get("notes"):
        record["notes"] = body["notes"]

    reviewed_bytes, warnings, changes = None, [], None
    if decision == "accepted":
        extracted = json.loads(
            _read_exact(ext["ir_key"], ext.get("ir_version_id"), ext["ir_sha256"])
        )
        reviewed, changes, problems = prepare_reviewed_ir(
            extracted, body["ir"], body.get("answers", {}), reviewer, now, body.get("notes")
        )
        if problems:
            return _error(
                400, "invalid_review", "the review changes something it may not", problems
            )
        issues = validate_ir(reviewed)
        bad = [i for i in issues if i.severity == "error"]
        if bad:
            details = [{"path": i.path, "code": i.code, "message": i.message} for i in bad[:100]]
            return _error(400, "invalid_ir", f"the reviewed IR has {len(bad)} error(s)", details)
        warnings = [
            {"path": i.path, "code": i.code, "message": i.message}
            for i in issues
            if i.severity == "warning"
        ]
        reviewed_bytes = _canonical(reviewed)
        record["answers"] = {q["id"]: q["answer"] for q in reviewed["questions"] if _answered(q)}
        record["changes"] = changes
        record["warnings"] = warnings
    else:
        record["reason"] = body["reason"]

    # 1. Claim: only one review can be in flight, and only for the current task token.
    claim_id = uuid.uuid4().hex
    claim = {
        "state": "claimed",
        "claim_id": claim_id,
        "decision": decision,
        "reviewed_by": reviewer,
        "reviewed_at": now,
    }
    try:
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET review_submission = :claim",
            ConditionExpression=(
                "#s = :awaiting AND attribute_not_exists(review_submission) "
                "AND review_task_token = :token"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":claim": claim,
                ":awaiting": "AWAITING_REVIEW",
                ":token": token,
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return _error(409, "review_in_progress", "another review was submitted at the same time")

    # 2. Write the reviewed IR and the review record; 3. finish the submission.
    try:
        prefix = f"jobs/{job_id}/ir"
        submission = {**claim, "state": "submitted"}
        if reviewed_bytes is not None:
            stored = _put_json(f"{prefix}/reviewed.json", reviewed_bytes)
            record["reviewed_ir"] = stored
            submission.update(
                {"ir_key": stored["key"], "ir_sha256": stored["sha256"]}
                | ({"ir_version_id": stored["version_id"]} if "version_id" in stored else {})
            )
            submission["changes"] = {k: len(v) for k, v in changes.items()}
            submission["answers"] = len(record["answers"])
            submission["warnings"] = len(warnings)
        else:
            submission["reason"] = record["reason"]
        stored = _put_json(f"{prefix}/review.json", _canonical(record))
        submission.update(
            {"record_key": stored["key"], "record_sha256": stored["sha256"]}
            | ({"record_version_id": stored["version_id"]} if "version_id" in stored else {})
        )
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET review_submission = :submission",
            ConditionExpression="review_submission.claim_id = :claim",
            ExpressionAttributeValues={":submission": submission, ":claim": claim_id},
        )
    except Exception:
        _release_claim(job_id, claim_id)
        raise

    # 4. Resume the workflow. It applies the review to the job (REVIEWED or REJECTED).
    try:
        _sfn().send_task_success(taskToken=token, output=json.dumps({"decision": decision}))
    except ClientError as exc:
        _release_claim(job_id, claim_id)
        if exc.response["Error"]["Code"] in CLOSED_TASK_ERRORS:
            return _error(409, "review_closed", "the review window for this job has closed")
        raise

    logger.info(
        json.dumps(
            {
                "event": "review_submitted",
                "job_id": job_id,
                "decision": decision,
                "reviewed_by": reviewer,
            }
        )
    )
    out: dict[str, Any] = {
        "job_id": job_id,
        "decision": decision,
        "message": "Review recorded. The workflow is resuming; the job becomes "
        f"{'REVIEWED' if decision == 'accepted' else 'REJECTED'} within a few seconds.",
        "record_key": submission["record_key"],
    }
    if reviewed_bytes is not None:
        out.update({"reviewed_ir": record["reviewed_ir"], "changes": changes, "warnings": warnings})
    return _response(202, out)


ROUTES = {
    ("POST", "/jobs"): create_job,
    ("GET", "/jobs/{id}"): get_job,
    ("GET", "/jobs/{id}/ir"): get_ir,
    ("POST", "/jobs/{id}/review"): submit_review,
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
