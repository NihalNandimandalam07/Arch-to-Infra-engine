"""The generation Lambda (src/generation/handler.py). DynamoDB is mocked by moto; AgentCore and
SNS are fakes that record what was sent."""

import io
import json

import boto3
import pytest
from moto import mock_aws

from generation import handler

TABLE = "a2i-jobs"
JOB = "0123456789abcdef0123456789abcdef"
EXEC = "arn:aws:states:us-east-1:123456789012:execution:a2i-job-workflow:a"
RUNTIME = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/a2i_agents-abc"


class FakeAgentCore:
    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or {"status": "started", "job_id": JOB}

    def invoke_agent_runtime(self, **kwargs):
        self.calls.append(kwargs)
        return {"response": io.BytesIO(json.dumps(self.answer).encode()), "statusCode": 200}


class FakeSns:
    def __init__(self):
        self.published = []

    def publish(self, **kwargs):
        self.published.append(kwargs)
        return {"MessageId": f"m-{len(self.published)}"}


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    for k, v in {
        "JOBS_TABLE": TABLE,
        "AGENT_RUNTIME_ARN": RUNTIME,
        "NOTIFY_TOPIC_ARN": "arn:aws:sns:us-east-1:123456789012:a2i",
        "ARTIFACTS_BUCKET": "a2i-artifacts",
        "API_URL": "https://api.example",
    }.items():
        monkeypatch.setenv(k, v)  # fmt: skip
    handler._table.cache_clear()
    agentcore, sns = FakeAgentCore(), FakeSns()
    monkeypatch.setattr(handler, "_agentcore", lambda: agentcore)
    monkeypatch.setattr(handler, "_sns", lambda: sns)
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        table = boto3.resource("dynamodb").Table(TABLE)
        table.put_item(Item={"job_id": JOB, "status": "REVIEWED", "execution_arn": EXEC,
                             "deployment": {"name_prefix": "shop"}})  # fmt: skip
        yield table, agentcore, sns
    handler._table.cache_clear()


def call(action, **kw):
    return handler.lambda_handler({"action": action, "job_id": JOB, "execution_arn": EXEC, **kw},
                                  None)  # fmt: skip


def job(table):
    return table.get_item(Key={"job_id": JOB})["Item"]


def test_start_marks_the_job_generating_and_starts_the_runtime(aws):
    table, agentcore, _ = aws
    result = call("start", task_token="tok")
    assert result == {"status": "GENERATING", "job_id": JOB, "runtime": "started"}
    assert job(table)["status"] == "GENERATING"
    sent = agentcore.calls[0]
    assert sent["agentRuntimeArn"] == RUNTIME and sent["qualifier"] == "DEFAULT"
    assert len(sent["runtimeSessionId"]) >= 33 and JOB in sent["runtimeSessionId"]
    assert json.loads(sent["payload"]) == {"job_id": JOB, "execution_arn": EXEC,
                                           "task_token": "tok"}  # fmt: skip


def test_start_is_safe_to_retry(aws):
    table, agentcore, _ = aws
    call("start", task_token="tok")
    agentcore.answer = {"status": "already_running", "job_id": JOB}
    assert call("start", task_token="tok")["runtime"] == "already_running"


def test_start_refuses_a_job_that_is_not_reviewed(aws):
    table, agentcore, _ = aws
    table.update_item(Key={"job_id": JOB}, UpdateExpression="SET #s = :r",
                      ExpressionAttributeNames={"#s": "status"},
                      ExpressionAttributeValues={":r": "REJECTED"})  # fmt: skip
    with pytest.raises(ValueError, match="cannot be generated"):
        call("start", task_token="tok")
    assert not agentcore.calls


def test_start_fails_if_the_runtime_did_not_start_the_job(aws):
    aws[1].answer = {"error": "boom"}
    with pytest.raises(RuntimeError, match="didn't start job"):
        call("start", task_token="tok")


def test_a_job_owned_by_another_execution_is_refused(aws):
    with pytest.raises(ValueError, match="another execution"):
        handler.lambda_handler({"action": "start", "job_id": JOB, "execution_arn": "other",
                                "task_token": "t"}, None)  # fmt: skip


def generating(table, status="succeeded", **extra):
    table.update_item(
        Key={"job_id": JOB}, UpdateExpression="SET #s = :g, generation = :gen",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":g": "GENERATING", ":gen": {
            "status": status, "summary": "Built a three-tier web app.",
            "next_steps": ["Supply a real certificate ARN."],
            "attempts": [{"n": 1, "outcome": "generated", "passed": status == "succeeded",
                          "error_categories": [] if status == "succeeded" else ["policy"]}],
            "folder": f"jobs/{JOB}/terraform/attempt-1" if status == "succeeded" else None,
            "report_key": f"jobs/{JOB}/runs/job.json", **extra}},
    )  # fmt: skip


@pytest.mark.parametrize("status, final", [("succeeded", "GENERATED"),
                                           ("needs_attention", "NEEDS_ATTENTION"),
                                           ("failed", "FAILED")])  # fmt: skip
def test_complete_sets_the_final_status_and_emails_once(aws, status, final):
    table, _, sns = aws
    generating(table, status)
    assert call("complete") == {"status": final, "job_id": JOB}
    item = job(table)
    assert item["status"] == final
    assert item["generation"]["notified_at"] and item["generation"]["message_id"] == "m-1"
    email = sns.published[0]
    assert email["Subject"].startswith("[a2i] ") and "shop" in email["Subject"]
    assert len(email["Subject"]) <= 100
    assert "Built a three-tier web app." in email["Message"]
    assert "Supply a real certificate ARN." in email["Message"]
    assert f"https://api.example/jobs/{JOB}" in email["Message"]

    assert call("complete")["status"] == final, "a retry is fine"
    assert len(sns.published) == 1, "and emails only once"


def test_the_email_points_at_the_terraform_when_it_passed(aws):
    table, _, sns = aws
    generating(table)
    call("complete")
    message = sns.published[0]["Message"]
    assert f"s3://a2i-artifacts/jobs/{JOB}/terraform/attempt-1/" in message
    assert "1. passed every check" in message


def test_the_email_reports_a_passed_registry_gate_and_the_package(aws):
    table, _, sns = aws
    generating(table)
    zip_key = f"jobs/{JOB}/package/attempt-1/terraform.zip"
    table.update_item(Key={"job_id": JOB}, UpdateExpression="SET package = :p",
                      ExpressionAttributeValues={":p": {
                          "attempt": 1, "passed": True, "modules": 10, "problem_count": 0,
                          "problems": [], "zip_key": zip_key,
                          "zip_sha256": "ab" * 32}})  # fmt: skip
    call("complete")
    message = sns.published[0]["Message"]
    assert "Registry gate: passed (10 module calls" in message
    assert f"Package: s3://a2i-artifacts/{zip_key}" in message
    assert f"Package SHA-256: {'ab' * 32}" in message


def test_the_email_lists_what_the_registry_gate_stopped(aws):
    table, _, sns = aws
    generating(table, "needs_attention", reason="registry_gate")
    gate_key = f"jobs/{JOB}/package/attempt-1/gate.json"
    problem = {
        "check": "blocks",
        "file": "main.tf",
        "block": "resource.aws_s3_bucket.x",
        "message": "`resource` blocks aren't allowed",
    }
    table.update_item(Key={"job_id": JOB}, UpdateExpression="SET package = :p",
                      ExpressionAttributeValues={":p": {
                          "attempt": 1, "passed": False, "problem_count": 3,
                          "problems": [problem], "gate_key": gate_key}})  # fmt: skip
    assert call("complete")["status"] == "NEEDS_ATTENTION"
    message = sns.published[0]["Message"]
    assert "The registry gate stopped this Terraform (3 problem(s)):" in message
    assert ("  - [blocks] main.tf resource.aws_s3_bucket.x: `resource` blocks aren't allowed"
            in message)  # fmt: skip
    assert f"(all of them: s3://a2i-artifacts/{gate_key})" in message
    assert "Package:" not in message


def test_complete_needs_a_recorded_outcome(aws):
    with pytest.raises(ValueError, match="no recorded generation outcome"):
        call("complete")


def test_unknown_actions_are_refused(aws):
    with pytest.raises(ValueError, match="unknown action"):
        call("approve")
