"""Tests for the Ingest Lambda (src/ingest/handler.py), with DynamoDB and S3 mocked by moto."""

import hashlib
import io
import json

import boto3
import pytest
from moto import mock_aws
from PIL import Image

from ingest import handler

TABLE = "a2i-jobs"
BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"
KEY = f"jobs/{JOB}/input/diagram.png"
EXEC_A = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:a"
EXEC_B = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:b"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("JOBS_TABLE", TABLE)
    handler._table.cache_clear()
    handler._s3.cache_clear()
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        table().put_item(Item={"job_id": JOB, "status": "CREATED", "attempt": 0})
        yield
    handler._table.cache_clear()
    handler._s3.cache_clear()


def table():
    return boto3.resource("dynamodb").Table(TABLE)


def job() -> dict:
    return table().get_item(Key={"job_id": JOB})["Item"]


def png(size=(800, 600), color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def upload(data: bytes, key: str = KEY) -> str:
    return boto3.client("s3").put_object(Bucket=BUCKET, Key=key, Body=data)["VersionId"]


def run(version_id: str, execution: str = EXEC_A, key: str = KEY, job_id: str = JOB) -> dict:
    # Same shape the state machine's Prepare state builds from the S3 event.
    event = {
        "job_id": job_id,
        "execution_arn": execution,
        "s3": {"bucket": {"name": BUCKET}, "object": {"key": key, "version-id": version_id}},
    }
    return handler.lambda_handler(event, None)


def get(key: str) -> bytes:
    return boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read()


# --- success --------------------------------------------------------------------------------


def test_ingests_png(aws):
    data = png((3000, 1500))
    out = run(upload(data))

    assert out["status"] == "INGESTED"
    item = job()
    assert item["status"] == "INGESTED"
    assert item["execution_arn"] == EXEC_A
    ingest = item["ingest"]
    assert ingest["sha256"] == hashlib.sha256(data).hexdigest()
    assert ingest["media_type"] == "image/png"
    assert ingest["size_bytes"] == len(data)
    assert (ingest["width"], ingest["height"]) == (1568, 784)
    assert "page_count" not in ingest  # images have no pages; empty values are omitted

    normalized = get(f"jobs/{JOB}/input/normalized.png")
    assert hashlib.sha256(normalized).hexdigest() == ingest["normalized_sha256"]
    assert Image.open(io.BytesIO(normalized)).size == (1568, 784)

    meta = json.loads(get(f"jobs/{JOB}/input/ingest.json"))
    assert meta["sha256"] == ingest["sha256"]


def test_reads_the_exact_uploaded_version(aws):
    first, second = png(color="white"), png(color="black")
    v1 = upload(first)
    upload(second)  # a later overwrite must not change what this event ingests
    run(v1)
    assert job()["ingest"]["sha256"] == hashlib.sha256(first).hexdigest()


def test_pdf_is_rendered(aws):
    buf = io.BytesIO()
    Image.new("RGB", (842, 595), "white").save(buf, format="PDF", resolution=72)
    key = f"jobs/{JOB}/input/diagram.pdf"
    run(upload(buf.getvalue(), key), key=key)
    ingest = job()["ingest"]
    assert (ingest["media_type"], ingest["page_count"]) == ("application/pdf", 1)
    assert ingest["width"] == 1568


# --- idempotency ----------------------------------------------------------------------------


def test_second_execution_for_same_job_is_ignored(aws):
    v = upload(png())
    run(v, EXEC_A)
    before = job()
    out = run(v, EXEC_B)
    assert out["status"] == "IGNORED"
    assert job() == before


def test_retry_of_the_same_execution_is_allowed(aws):
    # A Step Functions retry after a crash between claim and finish must be able to complete.
    v = upload(png())
    assert handler._claim(JOB, EXEC_A)
    assert run(v, EXEC_A)["status"] == "INGESTED"


def test_upload_without_a_job_is_ignored(aws):
    other = "f" * 32
    key = f"jobs/{other}/input/diagram.png"
    assert run(upload(png(), key), key=key, job_id=other)["status"] == "IGNORED"


# --- rejected uploads -----------------------------------------------------------------------


def test_unsupported_file_marks_job_failed(aws):
    out = run(upload(b"GIF89a not really a diagram"))
    assert out["status"] == "FAILED"
    item = job()
    assert item["status"] == "FAILED"
    assert item["failure"] == {
        "code": "unsupported_file_type",
        "message": "file is not a PNG, JPEG or PDF",
        "stage": "ingest",
    }
    assert "ingest" not in item


def test_oversized_file_marks_job_failed(aws, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "100")
    run(upload(png()))
    assert job()["failure"]["code"] == "file_too_large"


@pytest.mark.parametrize(
    "key",
    [
        f"jobs/{'f' * 32}/input/diagram.png",  # another job's upload
        f"jobs/{JOB}/input/normalized.png",  # not an upload
        f"jobs/{JOB}/extra/input/diagram.png",
    ],
    ids=["other_job", "not_an_upload", "nested_path"],
)
def test_event_key_must_be_this_jobs_upload(aws, key):
    with pytest.raises(ValueError, match="unexpected upload key"):
        run("v1", key=key)
    assert job()["status"] == "CREATED"


def test_failed_job_cannot_be_ingested_later(aws):
    run(upload(b"not an image"), EXEC_A)
    assert run(upload(png()), EXEC_B)["status"] == "IGNORED"
    assert job()["status"] == "FAILED"
