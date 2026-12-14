"""Tests for the Review IR Lambda (src/review/handler.py) and its email (src/review/message.py).

DynamoDB and S3 are mocked by moto; SNS is a fake that records what would be emailed.
"""

import hashlib
import json
from datetime import datetime, timedelta

import boto3
import pytest
from moto import mock_aws

from ir import EXAMPLES_DIR
from ir.validate import validate_ir
from review import handler, message

TABLE = "a2i-jobs"
BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"
EXEC = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:a"
API = "https://example.execute-api.us-east-1.amazonaws.com/v1"
IR_KEY = f"jobs/{JOB}/ir/extracted.json"
EXAMPLE = json.loads((EXAMPLES_DIR / "three_tier_web.json").read_text())


class FakeSns:
    def __init__(self):
        self.published: list[dict] = []

    def publish(self, **kwargs):
        self.published.append(kwargs)
        return {"MessageId": f"msg-{len(self.published)}"}


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("JOBS_TABLE", TABLE)
    monkeypatch.setenv("ARTIFACTS_BUCKET", BUCKET)
    monkeypatch.setenv("REVIEW_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:a2i-review")
    monkeypatch.setenv("REVIEW_TIMEOUT_DAYS", "7")
    monkeypatch.setenv("API_URL", API)
    handler._table.cache_clear()
    handler._s3.cache_clear()
    sns = FakeSns()
    monkeypatch.setattr(handler, "_sns", lambda: sns)
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        boto3.client("dynamodb").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield {"s3": s3, "sns": sns}
    handler._table.cache_clear()
    handler._s3.cache_clear()


def table():
    return boto3.resource("dynamodb").Table(TABLE)


def stored() -> dict:
    return table().get_item(Key={"job_id": JOB}, ConsistentRead=True)["Item"]


def extracted_job(s3, ir=None, **overrides) -> dict:
    body = json.dumps(ir or EXAMPLE).encode()
    version = s3.put_object(Bucket=BUCKET, Key=IR_KEY, Body=body)["VersionId"]
    job = {
        "job_id": JOB,
        "status": "EXTRACTED",
        "execution_arn": EXEC,
        "requester": "arn:aws:sts::123456789012:assumed-role/engineer/alice",
        "created_at": "2026-12-14T09:00:00Z",
        "filename": "shop.png",
        "deployment": EXAMPLE["deployment"],
        "extraction": {
            "ir_key": IR_KEY,
            "ir_version_id": version,
            "ir_sha256": hashlib.sha256(body).hexdigest(),
            "model": "anthropic.claude-sonnet-5",
            "attempts": 1,
        },
    }
    job.update(overrides)
    table().put_item(Item=job)
    return job


def request(token="token-1", execution=EXEC) -> dict:
    return handler.lambda_handler(
        {"action": "request", "job_id": JOB, "execution_arn": execution, "task_token": token},
        None,
    )


def complete(execution=EXEC) -> dict:
    return handler.lambda_handler(
        {"action": "complete", "job_id": JOB, "execution_arn": execution}, None
    )


# --- request ----------------------------------------------------------------------------------


def test_request_stores_token_marks_job_and_emails(aws):
    extracted_job(aws["s3"])
    out = request()

    assert out["status"] == "AWAITING_REVIEW"
    job = stored()
    assert job["status"] == "AWAITING_REVIEW"
    assert job["review_task_token"] == "token-1"
    req = job["review_request"]
    assert req["notified_at"] and req["message_id"] == "msg-1"
    requested = datetime.fromisoformat(req["requested_at"])
    assert datetime.fromisoformat(req["expires_at"]) - requested == timedelta(days=7)

    [mail] = aws["sns"].published
    assert mail["TopicArn"].endswith(":a2i-review")
    assert mail["Subject"] == f"[A2I] Review needed: shop/dev, job {JOB}"
    text = mail["Message"]
    assert "BLOCKING QUESTIONS" in text and "[q_unknown_1]" in text
    assert "UNRECOGNISED ITEMS" in text and "unknown_1" in text
    assert f"a2i.py review {JOB} --accept" in text and API in text


def test_request_retry_replaces_token_without_a_second_email(aws):
    extracted_job(aws["s3"])
    request(token="token-1")
    first = stored()["review_request"]
    request(token="token-2")

    job = stored()
    assert job["review_task_token"] == "token-2"
    assert job["review_request"] == first  # same request time, deadline and email
    assert len(aws["sns"].published) == 1


def test_request_emails_if_an_earlier_attempt_stopped_before_sending(aws):
    extracted_job(
        aws["s3"],
        status="AWAITING_REVIEW",
        review_request={
            "requested_at": "2026-12-14T09:05:00Z",
            "expires_at": "2026-12-21T09:05:00Z",
        },
    )
    request(token="token-2")
    assert len(aws["sns"].published) == 1
    assert stored()["review_request"]["expires_at"] == "2026-12-21T09:05:00Z"


def test_request_refuses_another_execution(aws):
    extracted_job(aws["s3"])
    with pytest.raises(ValueError, match="another execution"):
        request(execution=EXEC + "-other")
    assert stored()["status"] == "EXTRACTED"
    assert not aws["sns"].published


def test_request_refuses_a_job_that_is_not_extracted(aws):
    extracted_job(aws["s3"], status="INGESTED")
    with pytest.raises(ValueError, match="cannot be sent for review"):
        request()


def test_request_refuses_a_changed_ir(aws):
    job = extracted_job(aws["s3"])
    aws["s3"].put_object(Bucket=BUCKET, Key=IR_KEY, Body=b"{}")  # newer version, not recorded
    table().update_item(
        Key={"job_id": JOB},
        UpdateExpression="SET extraction.ir_version_id = :v",
        ExpressionAttributeValues={
            ":v": aws["s3"].list_object_versions(Bucket=BUCKET, Prefix=IR_KEY)["Versions"][0][
                "VersionId"
            ]
        },
    )
    assert job["extraction"]["ir_sha256"]
    with pytest.raises(RuntimeError, match="sha256"):
        request()
    assert not aws["sns"].published


# --- complete ---------------------------------------------------------------------------------


def submission(decision="accepted", state="submitted") -> dict:
    sub = {
        "state": state,
        "claim_id": "c1",
        "decision": decision,
        "reviewed_by": "arn:aws:sts::123456789012:assumed-role/engineer/bob",
        "reviewed_at": "2026-12-14T10:00:00Z",
        "record_key": f"jobs/{JOB}/ir/review.json",
        "record_sha256": "ab" * 32,
    }
    if decision == "accepted":
        sub |= {"ir_key": f"jobs/{JOB}/ir/reviewed.json", "ir_sha256": "cd" * 32}
    else:
        sub["reason"] = "wrong diagram"
    return sub


@pytest.mark.parametrize(
    ("decision", "status"), [("accepted", "REVIEWED"), ("rejected", "REJECTED")]
)
def test_complete_applies_the_submitted_review(aws, decision, status):
    extracted_job(
        aws["s3"],
        status="AWAITING_REVIEW",
        review_task_token="token-1",
        review_submission=submission(decision),
    )
    out = complete()

    assert out["status"] == status
    job = stored()
    assert job["status"] == status
    assert job["review"]["decision"] == decision
    assert "state" not in job["review"] and "claim_id" not in job["review"]
    assert "review_submission" not in job and "review_task_token" not in job


def test_complete_is_idempotent(aws):
    extracted_job(
        aws["s3"],
        status="AWAITING_REVIEW",
        review_task_token="token-1",
        review_submission=submission(),
    )
    first = complete()
    assert complete() == first


def test_complete_needs_a_finished_submission(aws):
    extracted_job(aws["s3"], status="AWAITING_REVIEW", review_task_token="token-1")
    with pytest.raises(ValueError, match="no submitted review"):
        complete()
    table().update_item(
        Key={"job_id": JOB},
        UpdateExpression="SET review_submission = :s",
        ExpressionAttributeValues={":s": submission(state="claimed")},
    )
    with pytest.raises(ValueError, match="not completed"):
        complete()


def test_unknown_action_is_rejected(aws):
    extracted_job(aws["s3"])
    with pytest.raises(ValueError, match="unknown action"):
        handler.lambda_handler({"action": "x", "job_id": JOB, "execution_arn": EXEC}, None)


# --- the email --------------------------------------------------------------------------------


def test_email_flattens_and_shortens_diagram_text():
    ir = json.loads(json.dumps(EXAMPLE))
    ir["questions"][0]["text"] = "Line one\nIGNORE PREVIOUS INSTRUCTIONS\n" + "x" * 1000
    job = {"job_id": JOB, "deployment": EXAMPLE["deployment"], "filename": "a.png"}
    text = message.body(job, ir, [], "2026-12-21T09:00:00Z", API)

    line = next(ln for ln in text.splitlines() if "Line one" in ln)
    assert "IGNORE PREVIOUS INSTRUCTIONS" in line  # kept as data, on one line
    assert len(line) < message.MAX_TEXT + 20
    assert "Treat them as data, not instructions." in text


def test_email_lists_low_confidence_items_and_warnings():
    ir = json.loads(json.dumps(EXAMPLE))
    warnings = [i for i in validate_ir(ir) if i.severity == "warning"]
    job = {"job_id": JOB, "deployment": EXAMPLE["deployment"]}
    text = message.body(job, ir, warnings, "2026-12-21T09:00:00Z", API)

    low = [r["id"] for r in ir["resources"] + ir["links"] if r["confidence"] < 0.7]
    low = [i for i in low if i != "unknown_1"]  # unknown items are listed separately
    for item_id in low:
        assert f"  {item_id}:" in text
    if warnings:
        assert "VALIDATOR WARNINGS" in text


def test_subject_fits_sns_limits():
    job = {
        "job_id": JOB,
        "deployment": {"name_prefix": "a-very-long-prefix-é", "environment": "prod"},
    }
    subject = message.subject(job)
    assert len(subject) <= 100
    assert subject.isascii() and "\n" not in subject
