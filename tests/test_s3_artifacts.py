"""The S3 artifact store (src/agents/artifacts.py), against S3 mocked by moto."""

import boto3
import pytest
from moto import mock_aws

from agents.artifacts import ArtifactError, LocalArtifactStore, S3ArtifactStore, artifact_tools

BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"  # the API's job ids: uuid4 hex


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(Bucket=BUCKET,
                                     VersioningConfiguration={"Status": "Enabled"})  # fmt: skip
        yield client


@pytest.fixture
def store(s3) -> S3ArtifactStore:
    return S3ArtifactStore(BUCKET, JOB, client=s3)


def test_writes_and_reads_under_the_jobs_prefix(store, s3):
    store.write_json("analysis/architecture.json", {"pattern": "three_tier_web"})
    assert store.read_json("analysis/architecture.json") == {"pattern": "three_tier_web"}
    head = s3.head_object(Bucket=BUCKET, Key=f"jobs/{JOB}/analysis/architecture.json")
    assert head["ContentType"] == "application/json"
    assert store.exists("analysis/architecture.json")
    assert not store.exists("analysis/standards.json")


def test_write_once_unless_overwrite(store):
    store.write_text("runs/job.json", "{}")
    with pytest.raises(ArtifactError, match="already exists"):
        store.write_text("runs/job.json", "{}")
    store.write_text("runs/job.json", '{"v": 2}', overwrite=True)
    assert store.read_json("runs/job.json") == {"v": 2}


def test_missing_artifacts_are_artifact_errors(store):
    with pytest.raises(ArtifactError, match="doesn't exist"):
        store.read_text("ir/reviewed.json")


def test_keys_outside_the_job_are_refused(store):
    for key in ("../other/ir/reviewed.json", "/etc/passwd", "input/diagram.png", "ir"):
        with pytest.raises(ArtifactError):
            store.write_text(key, "x")


def test_list_returns_artifact_keys_under_a_folder(store, s3):
    for key in ("terraform/attempt-1/main.tf", "terraform/attempt-1/generation.json",
                "terraform/attempt-2/main.tf", "ir/enriched.json"):  # fmt: skip
        store.write_text(key, "x")
    s3.put_object(Bucket=BUCKET, Key=f"jobs/{JOB}/input/diagram.png", Body=b"png")
    s3.put_object(Bucket=BUCKET, Key=f"jobs/{JOB}x/ir/enriched.json", Body=b"other job")
    assert store.list("terraform/attempt-1") == [
        "terraform/attempt-1/generation.json",
        "terraform/attempt-1/main.tf",
    ]
    assert store.list() == [
        "ir/enriched.json",
        "terraform/attempt-1/generation.json",
        "terraform/attempt-1/main.tf",
        "terraform/attempt-2/main.tf",
    ]


def test_every_write_is_recorded_with_its_version_and_hash(store):
    sha = store.write_text("validation/attempt-1/report.json", '{"passed": true}')
    record = store.written["validation/attempt-1/report.json"]
    assert record["sha256"] == sha and record["version_id"]
    assert store.describe("validation/attempt-1/report.json") == record


def test_job_ids_follow_the_ir_pattern(s3, tmp_path):
    for bad in ("short", "has/slash" + "x" * 10, "dots..." + "x" * 10, ""):
        with pytest.raises(ArtifactError):
            S3ArtifactStore(BUCKET, bad, client=s3)
        with pytest.raises(ArtifactError):
            LocalArtifactStore(tmp_path, bad)
    LocalArtifactStore(tmp_path, JOB)  # real job ids work locally too
    LocalArtifactStore(tmp_path, "job-01example0001")


def test_agent_tools_work_on_the_s3_store(store):
    store.write_json("ir/reviewed.json", {"stage": "reviewed"})
    tools = {t.tool_name: t for t in artifact_tools(store, read=("ir",))}
    assert set(tools) == {"read_artifact", "list_artifacts"}
