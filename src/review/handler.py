"""Review IR Lambda (DESIGN.md §4, §6.1). Called by the job workflow with one of two actions.

request  {action, job_id, execution_arn, task_token}
    The ReviewIR state (lambda:invoke.waitForTaskToken). Stores the task token on the job,
    marks it AWAITING_REVIEW and emails the reviewers through SNS. The workflow then waits until
    POST /jobs/{id}/review resumes it with SendTaskSuccess, or the review window times out.
    Safe to retry: a retry replaces the token and doesn't email again once an email was sent.

complete {action, job_id, execution_arn}
    Runs after the workflow resumes. Moves the review recorded by the API (review_submission)
    to `review` and sets the job REVIEWED (accepted) or REJECTED (rejected). Idempotent.

Both actions act only on a job owned by the calling execution.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from typing import Any

import boto3

from ir.validate import validate_ir
from review import message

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


@cache
def _sns():
    return boto3.client("sns")


def _iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(UTC)


def _log(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def _plain(value: Any) -> Any:
    """DynamoDB values -> plain JSON values (Decimal -> int/float)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _load_job(job_id: str, execution_arn: str) -> dict[str, Any]:
    item = _table().get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    if item is None:
        raise ValueError(f"job {job_id} not found")
    if item.get("execution_arn") != execution_arn:
        raise ValueError(f"job {job_id} is owned by another execution")
    return _plain(item)


def load_extracted_ir(job: dict[str, Any]) -> dict[str, Any]:
    """The exact extracted IR version recorded on the job, with its SHA-256 checked."""
    ext = job.get("extraction") or {}
    kwargs = {"Bucket": _env("ARTIFACTS_BUCKET"), "Key": ext["ir_key"]}
    if ext.get("ir_version_id"):
        kwargs["VersionId"] = ext["ir_version_id"]
    body = _s3().get_object(**kwargs)["Body"].read()
    if hashlib.sha256(body).hexdigest() != ext["ir_sha256"]:
        raise RuntimeError(f"{ext['ir_key']} does not match the recorded sha256")
    return json.loads(body)


# --- request: store the token, mark AWAITING_REVIEW, send the email ---------------------------


def _request(job: dict[str, Any], execution_arn: str, task_token: str) -> dict[str, Any]:
    job_id = job["job_id"]
    if job["status"] not in ("EXTRACTED", "AWAITING_REVIEW"):
        raise ValueError(f"job {job_id} is {job['status']}; it cannot be sent for review")

    now = _now()
    previous = job.get("review_request") or {}
    request = {
        **previous,
        "requested_at": previous.get("requested_at", _iso(now)),
        "expires_at": previous.get(
            "expires_at", _iso(now + timedelta(days=int(_env("REVIEW_TIMEOUT_DAYS", "7"))))
        ),
    }
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression=(
            "SET #s = :awaiting, review_task_token = :token, review_request = :request, "
            "updated_at = :now"
        ),
        ConditionExpression="execution_arn = :me AND #s IN (:extracted, :awaiting)",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":awaiting": "AWAITING_REVIEW",
            ":extracted": "EXTRACTED",
            ":token": task_token,
            ":request": request,
            ":now": _iso(now),
            ":me": execution_arn,
        },
    )

    if not previous.get("notified_at"):
        ir = load_extracted_ir(job)
        warnings = [i for i in validate_ir(ir) if i.severity == "warning"]
        response = _sns().publish(
            TopicArn=_env("REVIEW_TOPIC_ARN"),
            Subject=message.subject(job),
            Message=message.body(job, ir, warnings, request["expires_at"], _env("API_URL")),
        )
        request["notified_at"] = _iso(_now())
        request["message_id"] = response.get("MessageId")
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression=(
                "SET review_request.notified_at = :at, review_request.message_id = :id"
            ),
            ConditionExpression="execution_arn = :me",
            ExpressionAttributeValues={
                ":at": request["notified_at"],
                ":id": request["message_id"],
                ":me": execution_arn,
            },
        )

    _log("review_requested", job_id=job_id, **request)
    return {"status": "AWAITING_REVIEW", "job_id": job_id, "review_request": request}


# --- complete: apply the review the API recorded ----------------------------------------------


def _complete(job: dict[str, Any], execution_arn: str) -> dict[str, Any]:
    job_id = job["job_id"]
    if job["status"] in ("REVIEWED", "REJECTED") and job.get("review"):  # a retry
        return {"status": job["status"], "job_id": job_id, "review": job["review"]}

    submission = job.get("review_submission")
    if job["status"] != "AWAITING_REVIEW" or not submission:
        raise ValueError(f"job {job_id} has no submitted review (status {job['status']})")
    if submission.get("state") != "submitted":
        raise ValueError(f"job {job_id}: the review submission was not completed")

    review = {k: v for k, v in submission.items() if k not in ("state", "claim_id")}
    status = "REVIEWED" if review["decision"] == "accepted" else "REJECTED"
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression=(
            "SET #s = :status, review = :review, updated_at = :now "
            "REMOVE review_submission, review_task_token"
        ),
        ConditionExpression="execution_arn = :me AND #s = :awaiting",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":status": status,
            ":review": review,
            ":now": _iso(_now()),
            ":me": execution_arn,
            ":awaiting": "AWAITING_REVIEW",
        },
    )
    _log("review_completed", job_id=job_id, status=status, decision=review["decision"])
    return {"status": status, "job_id": job_id, "review": review}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    action = event.get("action")
    job = _load_job(event["job_id"], event["execution_arn"])
    if action == "request":
        return _request(job, event["execution_arn"], event["task_token"])
    if action == "complete":
        return _complete(job, event["execution_arn"])
    raise ValueError(f"unknown action {action!r}")
