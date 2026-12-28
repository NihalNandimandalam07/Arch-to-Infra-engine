"""Tests for the intake API handler (src/api/handler.py), with DynamoDB and S3 mocked by moto."""

import base64
import json

import boto3
import pytest
from moto import mock_aws

from api import handler

TABLE = "a2i-jobs"
BUCKET = "a2i-artifacts-test"
CALLER = "arn:aws:sts::123456789012:assumed-role/engineer/alice"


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
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield
    handler._table.cache_clear()
    handler._s3.cache_clear()


def deployment(**overrides) -> dict:
    d = {
        "region": "us-east-1",
        "environment": "dev",
        "name_prefix": "shop",
        "owner": "platform-team",
        "tags": {"CostCenter": "1234"},
    }
    d.update(overrides)
    return d


def post_jobs(body, *, raw: str | None = None, b64: bool = False) -> dict:
    text = raw if raw is not None else json.dumps(body)
    event = {
        "httpMethod": "POST",
        "resource": "/jobs",
        "body": base64.b64encode(text.encode()).decode() if b64 else text,
        "isBase64Encoded": b64,
        "requestContext": {"identity": {"userArn": CALLER}},
    }
    return handler.lambda_handler(event, None)


def get_job(job_id: str) -> dict:
    event = {"httpMethod": "GET", "resource": "/jobs/{id}", "pathParameters": {"id": job_id}}
    return handler.lambda_handler(event, None)


def body_of(resp: dict) -> dict:
    return json.loads(resp["body"])


# --- POST /jobs -----------------------------------------------------------------------------


def test_create_job_stores_job_and_returns_upload_form(aws):
    resp = post_jobs({"filename": "Shop Diagram.PNG", "deployment": deployment()})
    assert resp["statusCode"] == 201
    out = body_of(resp)
    job_id = out["job_id"]

    assert out["status"] == "CREATED"
    upload = out["upload"]
    assert upload["key"] == f"jobs/{job_id}/input/diagram.png"
    assert upload["fields"]["key"] == upload["key"]
    assert upload["max_bytes"] == 10 * 1024 * 1024
    assert upload["expires_in"] == 900

    # The signed policy pins the key and caps the size.
    policy = json.loads(base64.b64decode(upload["fields"]["policy"]))
    assert ["content-length-range", 1, 10 * 1024 * 1024] in policy["conditions"]
    assert {"key": upload["key"]} in policy["conditions"]

    item = boto3.resource("dynamodb").Table(TABLE).get_item(Key={"job_id": job_id})["Item"]
    assert item["status"] == "CREATED"
    assert item["requester"] == CALLER
    assert item["media_type"] == "image/png"
    assert item["deployment"]["tags"] == {"CostCenter": "1234"}
    assert item["created_at"].endswith("Z")


@pytest.mark.parametrize(
    ("filename", "key_ext", "media_type"),
    [
        ("a.jpeg", "jpg", "image/jpeg"),
        ("a.JPG", "jpg", "image/jpeg"),
        ("a.pdf", "pdf", "application/pdf"),
    ],
)
def test_file_types_map_to_key_and_media_type(aws, filename, key_ext, media_type):
    out = body_of(post_jobs({"filename": filename, "deployment": deployment()}))
    assert out["upload"]["key"].endswith(f"/input/diagram.{key_ext}")
    assert body_of(get_job(out["job_id"]))["media_type"] == media_type


def test_base64_encoded_body_is_accepted(aws):
    resp = post_jobs({"filename": "a.png", "deployment": deployment()}, b64=True)
    assert resp["statusCode"] == 201


INVALID_BODIES = {
    "missing_deployment": ({"filename": "a.png"}, "/"),
    "unknown_top_level_field": (
        {"filename": "a.png", "deployment": deployment(), "extra": 1},
        "/",
    ),
    "unsupported_file_type": ({"filename": "a.gif", "deployment": deployment()}, "/filename"),
    "no_extension": ({"filename": "diagram", "deployment": deployment()}, "/filename"),
    "path_in_filename": ({"filename": "../a.png", "deployment": deployment()}, "/filename"),
    "bad_environment": (
        {"filename": "a.png", "deployment": deployment(environment="staging")},
        "/deployment/environment",
    ),
    "bad_name_prefix": (
        {"filename": "a.png", "deployment": deployment(name_prefix="My_App")},
        "/deployment/name_prefix",
    ),
    "missing_cost_center": (
        {"filename": "a.png", "deployment": deployment(tags={})},
        "/deployment/tags",
    ),
    "reserved_tag": (
        {"filename": "a.png", "deployment": deployment(tags={"CostCenter": "1", "Owner": "x"})},
        "/deployment/tags",
    ),
}


@pytest.mark.parametrize(("body", "path"), INVALID_BODIES.values(), ids=INVALID_BODIES.keys())
def test_invalid_requests_are_rejected_with_details(aws, body, path):
    resp = post_jobs(body)
    assert resp["statusCode"] == 400
    out = body_of(resp)
    assert out["error"] == "invalid_request"
    assert path in [d["path"] for d in out["details"]]
    assert boto3.client("dynamodb").scan(TableName=TABLE)["Count"] == 0


def test_invalid_json_is_rejected(aws):
    resp = post_jobs(None, raw="{not json")
    assert resp["statusCode"] == 400
    assert body_of(resp)["error"] == "invalid_json"


def test_oversized_body_is_rejected(aws):
    resp = post_jobs(None, raw="x" * (handler.MAX_BODY_BYTES + 1))
    assert resp["statusCode"] == 413


# --- GET /jobs/{id} -------------------------------------------------------------------------


def test_get_job_returns_public_fields(aws):
    job_id = body_of(post_jobs({"filename": "a.png", "deployment": deployment()}))["job_id"]
    resp = get_job(job_id)
    assert resp["statusCode"] == 200
    out = body_of(resp)
    assert out["job_id"] == job_id
    assert out["status"] == "CREATED"
    assert out["attempt"] == 0  # Decimal from DynamoDB serialized as an int
    assert "upload_key" not in out


def test_get_job_includes_ingest_and_failure_details(aws):
    job_id = body_of(post_jobs({"filename": "a.png", "deployment": deployment()}))["job_id"]
    failure = {"code": "unsupported_file_type", "message": "no", "stage": "ingest"}
    evidence = {"intake": {"manifest_key": "jobs/x/manifest/01-intake.json", "files": 3}}
    extraction = {"ir_key": "jobs/x/ir/extracted.json", "resources": 12, "attempts": 1}
    boto3.resource("dynamodb").Table(TABLE).update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET failure = :f, evidence = :v, extraction = :x, execution_arn = :e",
        ExpressionAttributeValues={
            ":f": failure,
            ":v": evidence,
            ":x": extraction,
            ":e": "arn:aws:states:::execution:x",
        },
    )
    out = body_of(get_job(job_id))
    assert out["failure"] == failure
    assert out["evidence"] == evidence
    assert out["extraction"] == extraction
    assert "execution_arn" not in out  # internal


def test_get_job_includes_the_generation_outcome_without_internals(aws):
    job_id = body_of(post_jobs({"filename": "a.png", "deployment": deployment()}))["job_id"]
    generation = {"status": "succeeded", "summary": "Built it.", "attempts": [],
                  "evidence": [{"key": "jobs/x/runs/job.json", "version_id": "v",
                                "sha256": "0" * 64}]}  # fmt: skip
    boto3.resource("dynamodb").Table(TABLE).update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET generation = :g, generation_run = :r",
        ExpressionAttributeValues={":g": generation, ":r": {"token_sha256": "f" * 64}},
    )
    out = body_of(get_job(job_id))
    assert out["generation"] == {"status": "succeeded", "summary": "Built it.", "attempts": []}
    assert "generation_run" not in out


def test_get_unknown_job_is_404(aws):
    assert get_job("0" * 32)["statusCode"] == 404


def test_get_job_with_malformed_id_is_400(aws):
    assert get_job("bad id!")["statusCode"] == 400


# --- routing and failures -------------------------------------------------------------------


def test_unknown_route_is_404(aws):
    event = {"httpMethod": "DELETE", "resource": "/jobs/{id}"}
    assert handler.lambda_handler(event, None)["statusCode"] == 404


def test_internal_errors_do_not_leak_details(aws, monkeypatch):
    monkeypatch.setenv("JOBS_TABLE", "missing-table")
    handler._table.cache_clear()
    resp = post_jobs({"filename": "a.png", "deployment": deployment()})
    assert resp["statusCode"] == 500
    assert body_of(resp) == {"error": "internal_error", "message": "internal error"}
