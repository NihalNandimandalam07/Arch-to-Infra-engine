"""Tests for GET /jobs/{id}/ir and POST /jobs/{id}/review (src/api/handler.py, src/api/review.py).

DynamoDB and S3 are mocked by moto; Step Functions is a fake that records SendTaskSuccess.
"""

import copy
import hashlib
import json

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from api import handler
from ir import EXAMPLES_DIR

TABLE = "a2i-jobs"
BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"
REVIEWER = "arn:aws:sts::123456789012:assumed-role/engineer/bob"
IR_KEY = f"jobs/{JOB}/ir/extracted.json"
NORMALIZED_KEY = f"jobs/{JOB}/input/normalized.png"
EXAMPLE = json.loads((EXAMPLES_DIR / "three_tier_web.json").read_text())


class FakeSfn:
    def __init__(self):
        self.calls: list[dict] = []
        self.error: str | None = None

    def send_task_success(self, **kwargs):
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "x"}}, "SendTaskSuccess")
        self.calls.append(kwargs)
        return {}


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("JOBS_TABLE", TABLE)
    monkeypatch.setenv("ARTIFACTS_BUCKET", BUCKET)
    handler._table.cache_clear()
    handler._s3.cache_clear()
    sfn = FakeSfn()
    monkeypatch.setattr(handler, "_sfn", lambda: sfn)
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
        yield {"s3": s3, "sfn": sfn}
    handler._table.cache_clear()
    handler._s3.cache_clear()


def table():
    return boto3.resource("dynamodb").Table(TABLE)


def stored() -> dict:
    return table().get_item(Key={"job_id": JOB}, ConsistentRead=True)["Item"]


def waiting_job(s3, **overrides) -> dict:
    """A job waiting for review: extracted IR and normalised image in S3, token on the job."""
    body = json.dumps(EXAMPLE, indent=2).encode()
    ir_version = s3.put_object(Bucket=BUCKET, Key=IR_KEY, Body=body)["VersionId"]
    png_version = s3.put_object(Bucket=BUCKET, Key=NORMALIZED_KEY, Body=b"png")["VersionId"]
    job = {
        "job_id": JOB,
        "status": "AWAITING_REVIEW",
        "execution_arn": "arn:aws:states:us-east-1:123456789012:execution:wf:a",
        "deployment": EXAMPLE["deployment"],
        "ingest": {"normalized_key": NORMALIZED_KEY, "normalized_version_id": png_version},
        "extraction": {
            "ir_key": IR_KEY,
            "ir_version_id": ir_version,
            "ir_sha256": hashlib.sha256(body).hexdigest(),
        },
        "review_task_token": "secret-token",
        "review_request": {"requested_at": "2026-12-14T09:00:00Z", "expires_at": "2026-12-21"},
    }
    job.update(overrides)
    table().put_item(Item=job)
    return job


def call(method, path, body=None, *, raw=None, query=None, caller=REVIEWER) -> dict:
    event = {
        "httpMethod": method,
        "resource": path,
        "pathParameters": {"id": JOB},
        "queryStringParameters": query,
        "body": raw if raw is not None else (json.dumps(body) if body is not None else None),
        "requestContext": {"identity": {"userArn": caller}},
    }
    return handler.lambda_handler(event, None)


def body_of(resp) -> dict:
    return json.loads(resp["body"])


def good_review_ir() -> dict:
    """The extracted IR with the unknown item removed and the blocking question answered."""
    ir = copy.deepcopy(EXAMPLE)
    ir["resources"] = [r for r in ir["resources"] if r["id"] != "unknown_1"]
    for q in ir["questions"]:
        if q["id"] == "q_unknown_1":
            q["answer"] = "It is a CloudWatch agent icon; not infrastructure. Removed."
    return ir


def review(body, **kw) -> dict:
    return call("POST", "/jobs/{id}/review", body, **kw)


def get_object(s3, key) -> dict:
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


# --- GET /jobs/{id}/ir --------------------------------------------------------------------------


def test_get_ir_returns_ir_open_questions_and_diagram_link(aws):
    job = waiting_job(aws["s3"])
    resp = call("GET", "/jobs/{id}/ir")
    assert resp["statusCode"] == 200
    out = body_of(resp)
    assert out["stage"] == "extracted" and out["ir"] == EXAMPLE
    assert out["ir_sha256"] == job["extraction"]["ir_sha256"]
    assert {q["id"] for q in out["open_questions"]} == {"q_unknown_1", "q_az_b"}
    assert out["diagram"]["expires_in"] == 900
    assert NORMALIZED_KEY in out["diagram"]["url"]
    assert out["review_request"]["expires_at"] == "2026-12-21"


def test_get_reviewed_ir_before_review_is_a_conflict(aws):
    waiting_job(aws["s3"])
    resp = call("GET", "/jobs/{id}/ir", query={"stage": "reviewed"})
    assert resp["statusCode"] == 409
    assert body_of(resp)["error"] == "ir_not_available"


def test_get_ir_rejects_an_unknown_stage(aws):
    waiting_job(aws["s3"])
    assert call("GET", "/jobs/{id}/ir", query={"stage": "final"})["statusCode"] == 400


def test_get_ir_before_extraction_is_a_conflict(aws):
    table().put_item(Item={"job_id": JOB, "status": "INGESTED"})
    assert call("GET", "/jobs/{id}/ir")["statusCode"] == 409


def test_get_ir_refuses_a_changed_file(aws):
    waiting_job(aws["s3"])
    table().update_item(
        Key={"job_id": JOB},
        UpdateExpression="SET extraction.ir_sha256 = :h",
        ExpressionAttributeValues={":h": "0" * 64},
    )
    assert call("GET", "/jobs/{id}/ir")["statusCode"] == 500


def test_get_job_hides_the_task_token(aws):
    waiting_job(aws["s3"], review_submission={"state": "claimed"})
    out = body_of(call("GET", "/jobs/{id}"))
    assert out["status"] == "AWAITING_REVIEW" and "review_request" in out
    assert "review_task_token" not in out and "review_submission" not in out
    assert "secret-token" not in json.dumps(out)


# --- POST /jobs/{id}/review: accept -----------------------------------------------------------


def test_accept_stores_reviewed_ir_and_resumes_the_workflow(aws):
    waiting_job(aws["s3"])
    ir = good_review_ir()
    ir["resources"][0]["label"] = "Customers"  # users: changed by the reviewer
    resp = review(
        {"decision": "accept", "ir": ir, "answers": {"q_az_b": "Yes, two AZs"}, "notes": "ok"}
    )
    assert resp["statusCode"] == 202, resp["body"]
    out = body_of(resp)
    assert out["decision"] == "accepted"
    assert out["changes"] == {"added": [], "removed": ["unknown_1"], "changed": ["users"]}

    reviewed = get_object(aws["s3"], f"jobs/{JOB}/ir/reviewed.json")
    assert reviewed["stage"] == "reviewed"
    assert reviewed["review"]["reviewed_by"] == REVIEWER
    assert reviewed["review"]["notes"] == "ok"
    assert "removed: unknown_1" in reviewed["review"]["changes_summary"]
    by_id = {r["id"]: r for r in reviewed["resources"]}
    assert by_id["users"]["origin"] == "engineer" and by_id["users"]["confidence"] == 1.0
    assert by_id["vpc_main"]["origin"] == "diagram"  # unchanged keeps the model's origin
    questions = {q["id"]: q for q in reviewed["questions"]}
    assert questions["q_az_b"]["answer"] == "Yes, two AZs"
    assert all(q["answered_by"] == REVIEWER for q in questions.values())

    record = get_object(aws["s3"], f"jobs/{JOB}/ir/review.json")
    assert record["decision"] == "accepted" and record["reviewed_by"] == REVIEWER
    assert record["extracted_ir"]["key"] == IR_KEY
    assert set(record["answers"]) == {"q_unknown_1", "q_az_b"}

    sub = stored()["review_submission"]
    assert sub["state"] == "submitted" and sub["decision"] == "accepted"
    assert sub["ir_sha256"] == out["reviewed_ir"]["sha256"]
    assert sub["changes"] == {"added": 0, "removed": 1, "changed": 1}
    assert stored()["status"] == "AWAITING_REVIEW"  # the workflow moves it on

    [resume] = aws["sfn"].calls
    assert resume["taskToken"] == "secret-token"
    assert json.loads(resume["output"]) == {"decision": "accepted"}


def test_reviewer_cannot_relabel_model_output_as_their_own(aws):
    waiting_job(aws["s3"])
    ir = good_review_ir()
    for r in ir["resources"]:
        r["origin"], r["confidence"] = "engineer", 1.0  # unchanged items, relabelled
    assert review({"decision": "accept", "ir": ir})["statusCode"] == 202
    reviewed = get_object(aws["s3"], f"jobs/{JOB}/ir/reviewed.json")
    originals = {r["id"]: r for r in EXAMPLE["resources"]}
    for r in reviewed["resources"]:
        assert r["origin"] == "diagram"
        assert r["confidence"] == originals[r["id"]]["confidence"]


def test_added_resource_is_the_engineers(aws):
    waiting_job(aws["s3"])
    ir = good_review_ir()
    ir["resources"].append(
        {
            "id": "s3_logs",
            "type": "s3_bucket",
            "label": "Logs",
            "origin": "diagram",
            "confidence": 0.2,
            "properties": {},
        }
    )
    out = body_of(review({"decision": "accept", "ir": ir}))
    assert out["changes"]["added"] == ["s3_logs"]
    added = next(
        r
        for r in get_object(aws["s3"], f"jobs/{JOB}/ir/reviewed.json")["resources"]
        if r["id"] == "s3_logs"
    )
    assert added["origin"] == "engineer" and added["confidence"] == 1.0


def test_accept_with_open_problems_lists_every_error_and_changes_nothing(aws):
    waiting_job(aws["s3"])
    resp = review({"decision": "accept", "ir": copy.deepcopy(EXAMPLE)})  # nothing fixed
    assert resp["statusCode"] == 400
    out = body_of(resp)
    assert out["error"] == "invalid_ir"
    codes = {d["code"] for d in out["details"]}
    assert {"unresolved_unknown", "unanswered_blocking_question"} <= codes
    assert "review_submission" not in stored()
    assert not aws["sfn"].calls
    versions = aws["s3"].list_object_versions(Bucket=BUCKET, Prefix=f"jobs/{JOB}/ir/")["Versions"]
    assert {v["Key"] for v in versions} == {IR_KEY}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda ir: ir["deployment"].update(environment="prod"), "deployment"),
        (lambda ir: ir.update(job_id="someone-else"), "job_id"),
        (lambda ir: ir["questions"].pop(), "was removed"),
        (lambda ir: ir["questions"][0].update(severity="advisory"), "must keep severity"),
    ],
)
def test_accept_refuses_changes_a_reviewer_may_not_make(aws, change, message):
    waiting_job(aws["s3"])
    ir = good_review_ir()
    change(ir)
    resp = review({"decision": "accept", "ir": ir})
    assert resp["statusCode"] == 400
    out = body_of(resp)
    assert out["error"] == "invalid_review"
    assert any(message in d["message"] for d in out["details"])


def test_answer_to_a_missing_question_is_refused(aws):
    waiting_job(aws["s3"])
    resp = review({"decision": "accept", "ir": good_review_ir(), "answers": {"q_nope": "x"}})
    assert resp["statusCode"] == 400
    assert body_of(resp)["details"][0]["path"] == "/answers/q_nope"


# --- POST /jobs/{id}/review: reject -----------------------------------------------------------


def test_reject_records_the_reason_and_resumes_the_workflow(aws):
    waiting_job(aws["s3"])
    resp = review({"decision": "reject", "reason": "Wrong diagram uploaded"})
    assert resp["statusCode"] == 202
    record = get_object(aws["s3"], f"jobs/{JOB}/ir/review.json")
    assert record["decision"] == "rejected" and record["reason"] == "Wrong diagram uploaded"
    sub = stored()["review_submission"]
    assert sub["reason"] == "Wrong diagram uploaded" and "ir_key" not in sub
    keys = {
        v["Key"]
        for v in aws["s3"].list_object_versions(Bucket=BUCKET, Prefix=f"jobs/{JOB}/ir/")["Versions"]
    }
    assert f"jobs/{JOB}/ir/reviewed.json" not in keys
    assert json.loads(aws["sfn"].calls[0]["output"]) == {"decision": "rejected"}


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "reject"},  # no reason
        {"decision": "accept"},  # no IR
        {"decision": "maybe", "reason": "x"},
        {"decision": "reject", "reason": "x", "extra": 1},
        {"decision": "accept", "ir": {}, "answers": {"Bad Id": "x"}},
    ],
)
def test_malformed_review_requests_are_refused(aws, body):
    waiting_job(aws["s3"])
    resp = review(body)
    assert resp["statusCode"] == 400
    assert body_of(resp)["error"] == "invalid_request"


def test_oversized_review_is_refused(aws):
    waiting_job(aws["s3"])
    resp = review(None, raw=json.dumps({"decision": "reject", "reason": "x" * 2_000_000}))
    assert resp["statusCode"] == 413


# --- POST /jobs/{id}/review: state and races ----------------------------------------------------


def test_review_of_a_job_not_awaiting_review_is_a_conflict(aws):
    waiting_job(aws["s3"], status="EXTRACTED")
    resp = review({"decision": "reject", "reason": "x"})
    assert resp["statusCode"] == 409
    assert body_of(resp)["error"] == "not_awaiting_review"


def test_second_review_is_a_conflict(aws):
    waiting_job(aws["s3"])
    assert review({"decision": "reject", "reason": "first"})["statusCode"] == 202
    resp = review({"decision": "reject", "reason": "second"})
    assert resp["statusCode"] == 409
    assert body_of(resp)["error"] == "review_in_progress"
    assert len(aws["sfn"].calls) == 1


def test_closed_review_window_is_a_conflict_and_releases_the_claim(aws):
    waiting_job(aws["s3"])
    aws["sfn"].error = "TaskTimedOut"
    resp = review({"decision": "reject", "reason": "late"})
    assert resp["statusCode"] == 409
    assert body_of(resp)["error"] == "review_closed"
    assert "review_submission" not in stored()


def test_unexpected_workflow_error_releases_the_claim_for_a_retry(aws):
    waiting_job(aws["s3"])
    aws["sfn"].error = "ThrottlingException"
    assert review({"decision": "reject", "reason": "x"})["statusCode"] == 500
    assert "review_submission" not in stored()
    aws["sfn"].error = None
    assert review({"decision": "reject", "reason": "x"})["statusCode"] == 202


def test_review_of_a_missing_job_is_not_found(aws):
    assert review({"decision": "reject", "reason": "x"})["statusCode"] == 404
