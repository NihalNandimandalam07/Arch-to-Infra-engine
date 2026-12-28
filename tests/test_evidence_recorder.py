"""Tests for the evidence recorder (src/evidence/recorder.py), with S3 and DynamoDB mocked by moto.

moto enforces If-None-Match on PutObject but not on CopyObject, so ConditionalCopyS3 adds the
real S3 behaviour (412 PreconditionFailed when the key exists), verified against AWS.
"""

import base64
import hashlib
import io
import json

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from PIL import Image

from evidence import recorder
from evidence.recorder import EvidenceMismatch

TABLE = "a2i-jobs"
ARTIFACTS = "a2i-artifacts-test"
EVIDENCE = "a2i-evidence-test"
JOB = "0123456789abcdef0123456789abcdef"
EXEC = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:a"
DIAGRAM_KEY = f"jobs/{JOB}/input/diagram.png"
NORMALIZED_KEY = f"jobs/{JOB}/input/normalized.png"


class ConditionalCopyS3:
    """Delegates to a moto client; makes CopyObject honour IfNoneMatch='*' like real S3."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def copy_object(self, **kwargs):
        if kwargs.get("IfNoneMatch") == "*":
            try:
                self._client.head_object(Bucket=kwargs["Bucket"], Key=kwargs["Key"])
            except ClientError:
                pass
            else:
                raise ClientError(
                    {"Error": {"Code": "PreconditionFailed", "Message": "exists"}}, "CopyObject"
                )
        return self._client.copy_object(**kwargs)


def png(color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("JOBS_TABLE", TABLE)
    monkeypatch.setenv("ARTIFACTS_BUCKET", ARTIFACTS)
    monkeypatch.setenv("EVIDENCE_BUCKET", EVIDENCE)
    recorder._s3.cache_clear()
    recorder._table.cache_clear()
    with mock_aws():
        s3 = boto3.client("s3")
        for bucket in (ARTIFACTS, EVIDENCE):
            s3.create_bucket(Bucket=bucket)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        boto3.client("dynamodb").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(recorder, "_s3", lambda: ConditionalCopyS3(s3))
        yield s3
    recorder._table.cache_clear()


def table():
    return boto3.resource("dynamodb").Table(TABLE)


def ingested_job(s3, diagram=None, normalized=None, **overrides) -> dict:
    """Put the two input files in the artifacts bucket and an INGESTED job that describes them."""
    diagram = diagram or png("white")
    normalized = normalized or png("black")
    v1 = s3.put_object(Bucket=ARTIFACTS, Key=DIAGRAM_KEY, Body=diagram)["VersionId"]
    v2 = s3.put_object(Bucket=ARTIFACTS, Key=NORMALIZED_KEY, Body=normalized)["VersionId"]
    job = {
        "job_id": JOB,
        "status": "INGESTED",
        "execution_arn": EXEC,
        "requester": "arn:aws:sts::123456789012:assumed-role/engineer/alice",
        "created_at": "2026-12-02T10:00:00Z",
        "filename": "shop.png",
        "deployment": {"region": "us-east-1", "environment": "dev", "tags": {"CostCenter": "1"}},
        "attempt": 0,
        "ingest": {
            "source_key": DIAGRAM_KEY,
            "source_version_id": v1,
            "sha256": hashlib.sha256(diagram).hexdigest(),
            "normalized_key": NORMALIZED_KEY,
            "normalized_version_id": v2,
            "normalized_sha256": hashlib.sha256(normalized).hexdigest(),
            "width": 40,
            "height": 30,
        },
    }
    job.update(overrides)
    table().put_item(Item=job)
    return job


def run(checkpoint="intake", execution=EXEC) -> dict:
    return recorder.lambda_handler(
        {"job_id": JOB, "execution_arn": execution, "checkpoint": checkpoint}, None
    )


def evidence_get(s3, key) -> bytes:
    return s3.get_object(Bucket=EVIDENCE, Key=key)["Body"].read()


def manifest_key() -> str:
    return f"jobs/{JOB}/manifest/01-intake.json"


# --- success --------------------------------------------------------------------------------


def test_records_intake_evidence(aws):
    job = ingested_job(aws)
    out = run()

    assert out["manifest_key"] == manifest_key()
    assert out["files"] == 3
    # exact copies of the inputs
    assert hashlib.sha256(evidence_get(aws, DIAGRAM_KEY)).hexdigest() == job["ingest"]["sha256"]
    assert (
        hashlib.sha256(evidence_get(aws, NORMALIZED_KEY)).hexdigest()
        == job["ingest"]["normalized_sha256"]
    )
    # the request snapshot
    snapshot = json.loads(evidence_get(aws, f"jobs/{JOB}/intake/job.json"))
    assert snapshot["deployment"] == job["deployment"]
    assert snapshot["requester"] == job["requester"]
    assert snapshot["ingest"]["width"] == 40  # Decimal converted back to int
    assert "status" not in snapshot and "execution_arn" not in snapshot

    manifest = json.loads(evidence_get(aws, manifest_key()))
    assert (manifest["checkpoint"], manifest["sequence"]) == ("intake", 1)
    assert manifest["execution_arn"] == EXEC
    assert [(f["key"], f["kind"]) for f in manifest["files"]] == [
        (DIAGRAM_KEY, "copy"),
        (NORMALIZED_KEY, "copy"),
        (f"jobs/{JOB}/intake/job.json", "document"),
    ]
    assert manifest["files"][0]["source_version_id"] == job["ingest"]["source_version_id"]

    stored = table().get_item(Key={"job_id": JOB})["Item"]
    assert stored["evidence"]["intake"]["manifest_key"] == manifest_key()
    assert stored["evidence"]["intake"]["files"] == 3
    assert stored["status"] == "INGESTED"


def test_copies_have_s3_sha256_checksums(aws):
    ingested_job(aws)
    run()
    head = aws.head_object(Bucket=EVIDENCE, Key=DIAGRAM_KEY, ChecksumMode="ENABLED")
    assert base64.b64decode(head["ChecksumSHA256"]).hex() == hashlib.sha256(png()).hexdigest()


def test_seals_the_exact_version_even_if_the_artifact_changed_later(aws):
    job = ingested_job(aws)
    aws.put_object(Bucket=ARTIFACTS, Key=DIAGRAM_KEY, Body=png("red"))  # newer version
    run()
    assert hashlib.sha256(evidence_get(aws, DIAGRAM_KEY)).hexdigest() == job["ingest"]["sha256"]


# --- retries --------------------------------------------------------------------------------


def test_rerun_of_the_same_execution_is_idempotent(aws):
    ingested_job(aws)
    first = run()
    second = run()
    assert second["manifest_key"] == first["manifest_key"]
    versions = aws.list_object_versions(Bucket=EVIDENCE, Prefix=f"jobs/{JOB}/").get("Versions", [])
    assert len(versions) == 4  # 3 files + manifest, each written exactly once


def test_retry_after_partial_run_completes(aws):
    # An earlier attempt copied the diagram, then crashed.
    job = ingested_job(aws)
    aws.copy_object(
        Bucket=EVIDENCE,
        Key=DIAGRAM_KEY,
        CopySource={
            "Bucket": ARTIFACTS,
            "Key": DIAGRAM_KEY,
            "VersionId": job["ingest"]["source_version_id"],
        },
        ChecksumAlgorithm="SHA256",
    )
    assert run()["files"] == 3


# --- tampering and mismatches ---------------------------------------------------------------


def test_hash_mismatch_fails_and_writes_no_manifest(aws):
    ingested_job(aws)
    item = table().get_item(Key={"job_id": JOB})["Item"]
    item["ingest"]["sha256"] = "0" * 64  # what Ingest recorded no longer matches the bytes
    table().put_item(Item=item)
    with pytest.raises(EvidenceMismatch, match="diagram.png"):
        run()
    with pytest.raises(ClientError):
        aws.head_object(Bucket=EVIDENCE, Key=manifest_key())
    assert "evidence" not in table().get_item(Key={"job_id": JOB})["Item"]


def test_existing_evidence_with_other_content_is_rejected(aws):
    ingested_job(aws)
    aws.put_object(Bucket=EVIDENCE, Key=DIAGRAM_KEY, Body=b"forged", ChecksumAlgorithm="SHA256")
    with pytest.raises(EvidenceMismatch, match="existing evidence"):
        run()


def test_existing_manifest_with_other_files_is_rejected(aws):
    ingested_job(aws)
    forged = {"files": [{"key": "x", "sha256": "y"}]}
    aws.put_object(Bucket=EVIDENCE, Key=manifest_key(), Body=json.dumps(forged).encode())
    with pytest.raises(EvidenceMismatch, match="manifest"):
        run()


# --- input checks ---------------------------------------------------------------------------


def test_unknown_checkpoint_is_rejected(aws):
    ingested_job(aws)
    with pytest.raises(ValueError, match="unknown checkpoint"):
        run(checkpoint="lunch")


def test_job_owned_by_another_execution_is_rejected(aws):
    ingested_job(aws)
    with pytest.raises(ValueError, match="another execution"):
        run(execution=EXEC + "-other")


def test_job_that_is_not_ingested_is_rejected(aws):
    ingested_job(aws, status="CREATED")
    with pytest.raises(ValueError, match="not INGESTED"):
        run()


def test_missing_job_is_rejected(aws):
    with pytest.raises(ValueError, match="not found"):
        run()


# --- review checkpoint ----------------------------------------------------------------------


def reviewed_job(s3, decision="accepted") -> dict:
    """An INGESTED-then-reviewed job: extracted IR, review record and (if accepted) reviewed IR."""
    job = ingested_job(s3)
    files = {}
    names = ["extracted", "review"] + (["reviewed"] if decision == "accepted" else [])
    for name in names:
        body = json.dumps({"file": name}).encode()
        key = f"jobs/{JOB}/ir/{name}.json"
        version = s3.put_object(Bucket=ARTIFACTS, Key=key, Body=body)["VersionId"]
        files[name] = (key, version, hashlib.sha256(body).hexdigest())
    review = {
        "decision": decision,
        "reviewed_by": "arn:aws:sts::123456789012:assumed-role/engineer/bob",
        "reviewed_at": "2026-12-14T10:00:00Z",
        "record_key": files["review"][0],
        "record_version_id": files["review"][1],
        "record_sha256": files["review"][2],
    }
    if decision == "accepted":
        review |= dict(
            zip(("ir_key", "ir_version_id", "ir_sha256"), files["reviewed"], strict=True)
        )
    else:
        review["reason"] = "wrong diagram"
    status = "REVIEWED" if decision == "accepted" else "REJECTED"
    extraction = dict(
        zip(("ir_key", "ir_version_id", "ir_sha256"), files["extracted"], strict=True)
    )
    table().update_item(
        Key={"job_id": JOB},
        UpdateExpression="SET #s = :s, extraction = :e, review = :r",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": status, ":e": extraction, ":r": review},
    )
    return {**job, "status": status, "extraction": extraction, "review": review, "files": files}


def test_records_review_evidence_for_an_accepted_review(aws):
    job = reviewed_job(aws)
    out = run(checkpoint="review")

    assert out["manifest_key"] == f"jobs/{JOB}/manifest/02-review.json"
    assert out["files"] == 4  # extracted IR, review record, reviewed IR, job snapshot
    for key, _, sha in job["files"].values():
        assert hashlib.sha256(evidence_get(aws, key)).hexdigest() == sha
    snapshot = json.loads(evidence_get(aws, f"jobs/{JOB}/review/job.json"))
    assert snapshot["review"]["decision"] == "accepted"
    assert snapshot["status"] == "REVIEWED"
    stored = table().get_item(Key={"job_id": JOB})["Item"]
    assert set(stored["evidence"]) == {"review"}
    # idempotent
    assert run(checkpoint="review")["manifest_version_id"] == out["manifest_version_id"]


def test_records_review_evidence_for_a_rejection(aws):
    job = reviewed_job(aws, decision="rejected")
    out = run(checkpoint="review")
    assert out["files"] == 3  # no reviewed IR
    assert "reviewed" not in job["files"]


def test_review_evidence_needs_a_completed_review(aws):
    ingested_job(aws, status="AWAITING_REVIEW")
    with pytest.raises(ValueError, match="no completed review"):
        run(checkpoint="review")


def test_review_evidence_rejects_a_changed_reviewed_ir(aws):
    job = reviewed_job(aws)
    key, _, _ = job["files"]["reviewed"]
    newer = aws.put_object(Bucket=ARTIFACTS, Key=key, Body=b"edited later")["VersionId"]
    table().update_item(
        Key={"job_id": JOB},
        UpdateExpression="SET review.ir_version_id = :v",
        ExpressionAttributeValues={":v": newer},
    )
    with pytest.raises(EvidenceMismatch):
        run(checkpoint="review")


# --- validation and closure: what the agent runtime recorded -----------------------------------


def generated_job(s3, status="succeeded"):
    """Job artifacts written through the S3 store, and a GENERATING job whose `generation` lists
    their exact versions, as the agent runtime records them."""
    from agents.artifacts import S3ArtifactStore

    store = S3ArtifactStore(ARTIFACTS, JOB, client=s3)
    keys = ["runs/job.json", "validation/attempt-1/report.json", "validation/attempt-1/plan.txt"]
    if status == "succeeded":
        keys += ["terraform/attempt-1/main.tf", "ir/enriched.json"]
    for key in keys:
        store.write_text(key, f"content of {key}\n")
    generation = {"status": status, "summary": "Built it.", "attempts": [],
                  "evidence": [store.describe(k) for k in keys]}  # fmt: skip
    table().put_item(Item={"job_id": JOB, "status": "GENERATING", "execution_arn": EXEC,
                           "generation": generation})  # fmt: skip
    return store, keys


def test_records_validation_evidence_for_a_passed_job(aws):
    store, keys = generated_job(aws)
    result = recorder.lambda_handler(
        {"job_id": JOB, "execution_arn": EXEC, "checkpoint": "validation"}, None
    )
    assert result["manifest_key"] == f"jobs/{JOB}/manifest/03-validation.json"
    manifest = json.loads(aws.get_object(Bucket=EVIDENCE, Key=result["manifest_key"])["Body"]
                          .read())  # fmt: skip
    sealed = {f["key"] for f in manifest["files"]}
    assert sealed == {store.s3_key(k) for k in keys} | {f"jobs/{JOB}/validation/job.json"}
    snapshot = json.loads(aws.get_object(Bucket=EVIDENCE, Key=f"jobs/{JOB}/validation/job.json")
                          ["Body"].read())  # fmt: skip
    assert snapshot["generation"]["status"] == "succeeded"
    assert "evidence" not in snapshot["generation"]
    assert table().get_item(Key={"job_id": JOB})["Item"]["evidence"]["validation"]["files"] == 6


def test_records_closure_evidence_for_a_job_that_needs_attention(aws):
    generated_job(aws, "needs_attention")
    result = recorder.lambda_handler(
        {"job_id": JOB, "execution_arn": EXEC, "checkpoint": "closure"}, None
    )
    assert result["manifest_key"] == f"jobs/{JOB}/manifest/05-closure.json"
    assert result["files"] == 4


def test_each_outcome_goes_under_its_own_checkpoint(aws):
    generated_job(aws, "needs_attention")
    with pytest.raises(ValueError, match="isn't recorded under validation"):
        recorder.lambda_handler({"job_id": JOB, "execution_arn": EXEC,
                                 "checkpoint": "validation"}, None)  # fmt: skip


def test_generation_evidence_seals_the_recorded_version(aws):
    store, _ = generated_job(aws)
    store.write_text("runs/job.json", "changed after the run\n", overwrite=True)
    recorder.lambda_handler({"job_id": JOB, "execution_arn": EXEC, "checkpoint": "validation"},
                            None)  # fmt: skip
    sealed = aws.get_object(Bucket=EVIDENCE, Key=f"jobs/{JOB}/runs/job.json")["Body"].read()
    assert sealed == b"content of runs/job.json\n"


def test_generation_evidence_never_seals_another_jobs_files(aws):
    generated_job(aws)
    item = table().get_item(Key={"job_id": JOB})["Item"]
    item["generation"]["evidence"][0]["key"] = "jobs/someone-else-entirely/runs/job.json"
    table().put_item(Item=item)
    with pytest.raises(ValueError, match="is not a file of job"):
        recorder.lambda_handler({"job_id": JOB, "execution_arn": EXEC,
                                 "checkpoint": "validation"}, None)  # fmt: skip


def test_generation_evidence_needs_a_generating_job_with_an_outcome(aws):
    table().put_item(Item={"job_id": JOB, "status": "REVIEWED", "execution_arn": EXEC})
    with pytest.raises(ValueError, match="no generation outcome"):
        recorder.lambda_handler({"job_id": JOB, "execution_arn": EXEC,
                                 "checkpoint": "closure"}, None)  # fmt: skip
