"""Validation in AWS: the CodeBuild runner (src/validation/run.py) and the orchestrator's client
(src/validation/client.py). S3 is mocked by moto; CodeBuild is a fake."""

import json

import boto3
import pytest
from moto import mock_aws

from agents.artifacts import S3ArtifactStore
from tools.validation import ValidationError, ValidationReport
from validation import run as runner
from validation.client import CodeBuildValidator, ValidationBuildError

BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"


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
    store = S3ArtifactStore(BUCKET, JOB, client=s3)
    store.write_text("terraform/attempt-1/main.tf", 'module "vpc" {}\n')
    store.write_json("terraform/attempt-1/generation.json", {"variables": []})
    return store


def env(**extra) -> dict:
    return {
        "ARTIFACTS_BUCKET": BUCKET,
        "JOB_ID": JOB,
        "ATTEMPT": "1",
        "PLAN": "true",
        "VARIABLES": json.dumps({"certificate_arn": "arn:placeholder"}),
        "PLACEHOLDERS": json.dumps({"certificate_arn": "arn:placeholder"}),
        **extra,
    }


# ---- the runner (inside CodeBuild) -------------------------------------------------------------


def test_the_runner_checks_the_attempt_and_uploads_the_reports(store, s3, tmp_path, monkeypatch):
    seen = {}

    def fake_validate(tf_dir, out_dir, **kw):
        seen.update(files=sorted(p.name for p in tf_dir.iterdir()), **kw)
        out_dir.mkdir(parents=True, exist_ok=True)
        report = ValidationReport(True, kw["plan"], placeholders=kw["placeholders"])
        (out_dir / "report.json").write_text(json.dumps(report.to_dict()))
        (out_dir / "plan.json").write_text('{"resource_changes": []}')
        (out_dir / "plan.txt").write_text("Plan: 81 to add")
        (out_dir / "tfplan").write_text("binary plan, never uploaded")
        return report

    monkeypatch.setattr(runner, "validate_attempt", fake_validate)
    report = runner.run(env(), client=s3, workdir=tmp_path)

    assert report["passed"] is True
    assert seen["files"] == ["generation.json", "main.tf"]
    assert seen["plan"] is True and seen["variables"] == {"certificate_arn": "arn:placeholder"}
    assert store.list("validation/attempt-1") == [
        "validation/attempt-1/plan.json",
        "validation/attempt-1/plan.txt",
        "validation/attempt-1/report.json",
    ]
    assert store.describe("validation/attempt-1/plan.txt")["sha256"]  # sealable by the recorder


def test_the_runner_refuses_bad_input(store, s3, tmp_path):
    with pytest.raises(ValueError, match="ATTEMPT must be"):
        runner.run(env(ATTEMPT="4"), client=s3, workdir=tmp_path)
    with pytest.raises(ValueError, match="no files in terraform/attempt-2"):
        runner.run(env(ATTEMPT="2"), client=s3, workdir=tmp_path)
    with pytest.raises(ValueError, match="VARIABLES must be"):
        runner.run(env(VARIABLES='{"bad name": "x"}'), client=s3, workdir=tmp_path)
    with pytest.raises(ValueError, match="PLACEHOLDERS must be"):
        runner.run(env(PLACEHOLDERS="[1]"), client=s3, workdir=tmp_path)


# ---- the client (the orchestrator's validator) -------------------------------------------------


class FakeCodeBuild:
    def __init__(self, statuses, write_report=None):
        self.statuses = list(statuses)
        self.write_report = write_report
        self.started, self.stopped = [], []

    def start_build(self, **kwargs):
        self.started.append(kwargs)
        return {"build": {"id": "a2i-validate:1", "buildStatus": "IN_PROGRESS"}}

    def batch_get_builds(self, ids):
        status = self.statuses.pop(0)
        if status == "SUCCEEDED" and self.write_report:
            self.write_report()
        return {"builds": [{"id": ids[0], "buildStatus": status}]}

    def stop_build(self, id):  # noqa: A002
        self.stopped.append(id)


def failed_report(store):
    def write():
        report = ValidationReport(False, True, errors=[
            ValidationError("policy", "policy", "flow logs are off", rule_id="NET-002",
                            resource="module.vpc_main.aws_vpc.this")])  # fmt: skip
        store.write_json("validation/attempt-1/report.json", report.to_dict(), overwrite=True)

    return write


def test_the_client_starts_a_build_waits_and_reads_the_report(store):
    codebuild = FakeCodeBuild(["IN_PROGRESS", "IN_PROGRESS", "SUCCEEDED"], failed_report(store))
    sleeps = []
    validator = CodeBuildValidator("a2i-validate", client=codebuild, sleep=sleeps.append)
    report = validator(store, 1, plan=True, variables={"certificate_arn": "arn:x"},
                       placeholders={"certificate_arn": "arn:x"})  # fmt: skip

    started = codebuild.started[0]
    assert started["projectName"] == "a2i-validate"
    assert started["idempotencyToken"] == f"{JOB}-attempt-1"
    variables = {v["name"]: v["value"] for v in started["environmentVariablesOverride"]}
    assert variables["JOB_ID"] == JOB and variables["ATTEMPT"] == "1"
    assert variables["PLAN"] == "true"
    assert json.loads(variables["VARIABLES"]) == {"certificate_arn": "arn:x"}
    assert all(v["type"] == "PLAINTEXT" for v in started["environmentVariablesOverride"])
    assert len(sleeps) == 3

    assert report.passed is False and report.categories == ["policy"]
    assert report.errors[0].rule_id == "NET-002"
    assert report.steps[0] == {"step": "codebuild", "ok": True, "build_id": "a2i-validate:1"}
    assert validator.builds == [{"id": "a2i-validate:1", "status": "SUCCEEDED"}]


def test_a_build_that_did_not_run_the_checks_is_an_error(store):
    validator = CodeBuildValidator("a2i-validate", client=FakeCodeBuild(["FAILED"]),
                                   sleep=lambda s: None)  # fmt: skip
    with pytest.raises(ValidationBuildError, match="ended FAILED"):
        validator(store, 1, plan=True, variables={}, placeholders={})


def test_a_build_that_takes_too_long_is_stopped(store):
    codebuild = FakeCodeBuild(["IN_PROGRESS"] * 10)
    validator = CodeBuildValidator("a2i-validate", client=codebuild, poll_seconds=10,
                                   timeout_seconds=30, sleep=lambda s: None)  # fmt: skip
    with pytest.raises(ValidationBuildError, match="took over 30 s"):
        validator(store, 1, plan=True, variables={}, placeholders={})
    assert codebuild.stopped == ["a2i-validate:1"]


def test_report_round_trip():
    report = ValidationReport(False, True, steps=[{"step": "plan", "ok": False}],
                              errors=[ValidationError("plan", "plan", "bad value", line=3)],
                              warnings=[{"source": "policy", "message": "w"}],
                              placeholders={"certificate_arn": "x"})  # fmt: skip
    again = ValidationReport.from_dict(report.to_dict())
    assert again.to_dict() == report.to_dict()
