"""The AgentCore entry point (src/agents/runtime.py). DynamoDB and S3 are mocked by moto; Step
Functions is a fake that records the callbacks; the orchestrator is a stand-in."""

import json
import threading
import time

import boto3
import pytest
from moto import mock_aws

from agents import runtime
from agents.orchestrator import JobResult
from agents.runtime import Deps, start

TABLE = "a2i-jobs"
BUCKET = "a2i-artifacts-test"
JOB = "0123456789abcdef0123456789abcdef"
EXEC = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:a"
TOKEN = "task-token-1"


class FakeSfn:
    def __init__(self):
        self.success, self.failure, self.heartbeats = [], [], 0

    def send_task_success(self, taskToken, output):  # noqa: N803 - boto3 names
        self.success.append((taskToken, json.loads(output)))

    def send_task_failure(self, taskToken, error, cause):  # noqa: N803
        self.failure.append((taskToken, error, cause))

    def send_task_heartbeat(self, taskToken):  # noqa: N803
        self.heartbeats += 1


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("ARTIFACTS_BUCKET", BUCKET)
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
        table = boto3.resource("dynamodb").Table(TABLE)
        table.put_item(Item={"job_id": JOB, "status": "GENERATING", "execution_arn": EXEC})
        yield s3, table


def fake_run_job(status="succeeded", calls=None, sleep=0.0):
    """Writes a job's artifacts the way the orchestrator would, and returns its result."""

    def run(store, config, *, validator, progress):
        if calls is not None:
            calls.append({"store": store, "config": config, "validator": validator})
        time.sleep(sleep)
        store.write_json("ir/enriched.json", {"stage": "enriched"})
        store.write_json("analysis/standards.json", {"risks": []})
        store.write_text("terraform/attempt-1/main.tf", "module {}\n")
        store.write_json("terraform/attempt-1/generation.json", {"variables": []})
        for name in ("report.json", "plan.json", "plan.txt"):
            store.write_text(f"validation/attempt-1/{name}", "{}")
        passed = status == "succeeded"
        report = {
            "summary": "Built it." if passed else "Policy NET-002 failed.",
            "next_steps": ["Supply a certificate."],
            "attempts": [{"n": 1, "outcome": "generated", "passed": passed,
                          "error_categories": [] if passed else ["policy"],
                          "folder": "terraform/attempt-1"}],
            "errors": [], "totals": {"seconds": 12.5, "input_tokens": 100, "output_tokens": 9},
        }  # fmt: skip
        store.write_json("runs/job.json", report, overwrite=True)
        progress("done")
        return JobResult(status, report, None)

    return run


def deps(aws, sfn, run_job, **kw) -> Deps:
    s3, table = aws
    return Deps(table=table, sfn=sfn, s3=s3, run_job=run_job, validator="codebuild-validator",
                registry="registry", account_id="123456789012", **kw)  # fmt: skip


def payload(**kw) -> dict:
    return {"job_id": JOB, "execution_arn": EXEC, "task_token": TOKEN, **kw}


def test_a_job_runs_and_reports_to_the_workflow(aws, monkeypatch):
    monkeypatch.setenv("CERTIFICATE_ARN", "arn:aws:acm:us-east-1:123456789012:certificate/abc")
    monkeypatch.setenv("ALARM_TOPIC_ARNS", "arn:aws:sns:us-east-1:123456789012:ops")
    sfn, calls = FakeSfn(), []
    answer = start(payload(), deps(aws, sfn, fake_run_job(calls=calls)), background=False)

    assert answer == {"status": "started", "job_id": JOB}
    call = calls[0]
    assert call["store"].bucket == BUCKET and call["store"].job_id == JOB
    assert call["config"].plan is True
    assert call["config"].context.certificate_arn.endswith("certificate/abc")
    assert call["config"].context.alarm_topic_arns == ("arn:aws:sns:us-east-1:123456789012:ops",)
    assert call["validator"] == "codebuild-validator"

    token, output = sfn.success[0]
    assert token == TOKEN and not sfn.failure
    assert output["status"] == "succeeded" and output["summary"] == "Built it."
    assert output["folder"] == f"jobs/{JOB}/terraform/attempt-1"
    assert output["report_key"] == f"jobs/{JOB}/runs/job.json"
    assert output["tokens"] == {"input_tokens": 100, "output_tokens": 9}
    assert "evidence" not in output, "file lists stay on the job, not in the workflow"

    job = aws[1].get_item(Key={"job_id": JOB})["Item"]
    assert job["generation"]["status"] == "succeeded"
    assert job["generation_run"]["token_sha256"] != TOKEN, "the token itself is never stored"
    sealed = {f["key"].removeprefix(f"jobs/{JOB}/") for f in job["generation"]["evidence"]}
    assert sealed == {"runs/job.json", "ir/enriched.json", "analysis/standards.json",
                      "terraform/attempt-1/main.tf", "terraform/attempt-1/generation.json",
                      "validation/attempt-1/report.json", "validation/attempt-1/plan.json",
                      "validation/attempt-1/plan.txt"}  # fmt: skip
    assert all(f["version_id"] and len(f["sha256"]) == 64 for f in job["generation"]["evidence"])


def test_a_job_that_needs_attention_seals_the_report_and_last_checks(aws):
    sfn = FakeSfn()
    start(payload(), deps(aws, sfn, fake_run_job("needs_attention")), background=False)
    job = aws[1].get_item(Key={"job_id": JOB})["Item"]
    sealed = {f["key"].removeprefix(f"jobs/{JOB}/") for f in job["generation"]["evidence"]}
    assert sealed == {
        "runs/job.json",
        "ir/enriched.json",
        "validation/attempt-1/report.json",
        "validation/attempt-1/plan.json",
        "validation/attempt-1/plan.txt",
    }
    assert sfn.success[0][1]["status"] == "needs_attention"
    assert sfn.success[0][1]["folder"] is None


def test_the_same_task_token_starts_the_job_only_once(aws):
    sfn, calls = FakeSfn(), []
    d = deps(aws, sfn, fake_run_job(calls=calls))
    start(payload(), d, background=False)
    aws[1].update_item(Key={"job_id": JOB}, UpdateExpression="SET #s = :g",
                       ExpressionAttributeNames={"#s": "status"},
                       ExpressionAttributeValues={":g": "GENERATING"})  # fmt: skip
    assert start(payload(), d, background=False)["status"] == "already_running"
    assert len(calls) == 1


def test_a_job_that_is_not_generating_or_not_ours_is_refused(aws):
    sfn = FakeSfn()
    with pytest.raises(ValueError, match="owned by another execution"):
        start(payload(execution_arn=EXEC + "x"), deps(aws, sfn, fake_run_job()),
              background=False)  # fmt: skip
    aws[1].update_item(Key={"job_id": JOB}, UpdateExpression="SET #s = :r",
                       ExpressionAttributeNames={"#s": "status"},
                       ExpressionAttributeValues={":r": "REVIEWED"})  # fmt: skip
    with pytest.raises(ValueError, match="status 'REVIEWED'"):
        start(payload(), deps(aws, sfn, fake_run_job()), background=False)
    assert not sfn.success and not sfn.failure


def test_bad_payloads_are_refused(aws):
    d = deps(aws, FakeSfn(), fake_run_job())
    with pytest.raises(ValueError, match="payload needs task_token"):
        start({"job_id": JOB, "execution_arn": EXEC}, d, background=False)
    with pytest.raises(ValueError, match="is not a job id"):
        start(payload(job_id="../../etc"), d, background=False)


def test_a_job_that_cannot_run_fails_the_task(aws):
    def broken(store, config, **kw):
        raise RuntimeError("registry index unreadable")

    sfn = FakeSfn()
    start(payload(), deps(aws, sfn, broken), background=False)
    token, error, cause = sfn.failure[0]
    assert token == TOKEN and error == "AgentRuntimeError"
    assert cause == "RuntimeError: registry index unreadable"
    job = aws[1].get_item(Key={"job_id": JOB})["Item"]
    assert job["generation"]["status"] == "failed"
    assert not sfn.success


def test_heartbeats_are_sent_while_the_job_runs(aws):
    sfn = FakeSfn()
    start(payload(), deps(aws, sfn, fake_run_job(sleep=0.35), heartbeat_seconds=0.1),
          background=False)  # fmt: skip
    assert sfn.heartbeats >= 2 and sfn.success


def test_the_entry_point_returns_at_once_and_keeps_the_session_busy(aws):
    class App:
        def __init__(self):
            self.active, self.events = set(), []

        def add_async_task(self, name, metadata=None):
            self.active.add(1)
            self.events.append(("add", name, metadata))
            return 1

        def complete_async_task(self, task_id):
            self.active.discard(task_id)
            self.events.append(("complete", task_id))

    app, sfn = App(), FakeSfn()
    release = threading.Event()

    def slow(store, config, **kw):
        release.wait(5)
        return fake_run_job()(store, config, **kw)

    answer = start(payload(), deps(aws, sfn, slow), app=app)
    assert answer["status"] == "started" and app.active == {1} and not sfn.success
    release.set()
    for _ in range(100):
        if sfn.success:
            break
        time.sleep(0.05)
    time.sleep(0.1)
    assert sfn.success and app.active == set()
    assert app.events[0] == ("add", "generate", {"job_id": JOB})


def test_the_agentcore_app_registers_the_entry_point():
    app = runtime.create_app()
    assert "main" in app.handlers
