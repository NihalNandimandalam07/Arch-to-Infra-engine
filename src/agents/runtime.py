"""The AgentCore Runtime entry point (DESIGN.md §4 "Execute Multi-Agent Workflow", §8).

The workflow's ExecuteAgents state invokes this with {job_id, execution_arn, task_token} (through
the generation Lambda) and waits for the task token. The entry point:

1. claims the job: it must be GENERATING and owned by that execution, and not already started
   with this task token (a repeated invocation returns "already_running" and starts nothing);
2. starts the job in a background thread and returns at once. While it runs, the session reports
   HealthyBusy, so AgentCore keeps it alive, and a heartbeat is sent to Step Functions every
   HEARTBEAT_SECONDS;
3. runs the orchestrator (agents.orchestrator.run_job) on the job's artifacts in S3, with the
   validation in CodeBuild (validation.client);
4. records the outcome on the job (`generation`: status, summary, attempts, and the exact file
   versions the evidence recorder seals) and calls SendTaskSuccess with the same outcome. If the
   job can't run at all, it calls SendTaskFailure; the workflow marks the job FAILED.

Configuration (environment variables of the runtime):
    JOBS_TABLE, ARTIFACTS_BUCKET, REGISTRY_BUCKET, VALIDATION_PROJECT   required
    TARGET_ACCOUNT_ID     the account the Terraform is for (default: the runtime's own)
    CERTIFICATE_ARN       ACM certificate for HTTPS listeners (else a placeholder in the plan)
    ALARM_TOPIC_ARNS      comma-separated SNS topics alarms notify
    KB_ID                 offers kb_search to the Requirements agent
    HEARTBEAT_SECONDS     default 60
    A2I_AGENT_*           model settings (agents.settings)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agents.artifacts import JOB_ID, S3ArtifactStore
from agents.generation import folder
from agents.orchestrator import REPORT_KEY, JobConfig, JobResult, run_job
from tools.generation import GenerationContext

log = logging.getLogger("a2i.runtime")
logging.basicConfig(level=logging.INFO)

ENRICHED, STANDARDS = "ir/enriched.json", "analysis/standards.json"
MAX_SUMMARY = 3000


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Deps:
    """The AWS clients and the job runner (tests replace them)."""

    table: Any = None
    sfn: Any = None
    s3: Any = None
    run_job: Any = run_job
    validator: Any = None
    registry: Any = None
    kb: Any = None
    account_id: str | None = None
    heartbeat_seconds: float = 60.0
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> Deps:
        import boto3

        from tools.registry import Registry
        from validation.client import CodeBuildValidator

        region = _env("AWS_REGION", "us-east-1")
        kb_id = os.environ.get("KB_ID")
        return cls(
            table=boto3.resource("dynamodb").Table(_env("JOBS_TABLE")),
            sfn=boto3.client("stepfunctions"),
            s3=boto3.client("s3"),
            validator=CodeBuildValidator(_env("VALIDATION_PROJECT")),
            registry=Registry.from_s3(_env("REGISTRY_BUCKET"), region=region),
            kb=(kb_id, boto3.client("bedrock-agent-runtime")) if kb_id else None,
            account_id=os.environ.get("TARGET_ACCOUNT_ID")
            or boto3.client("sts").get_caller_identity()["Account"],
            heartbeat_seconds=float(_env("HEARTBEAT_SECONDS", "60")),
        )


# ---- claiming the job ---------------------------------------------------------------------------


class AlreadyRunning(Exception):  # noqa: N818 - a state, not an error
    """This job was already started with this task token."""


def claim(table: Any, job_id: str, execution_arn: str, task_token: str) -> None:
    """Mark the job as started by this task token; refuse anything else."""
    from botocore.exceptions import ClientError

    token_sha = _sha(task_token)
    try:
        table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET generation_run = :run, updated_at = :now",
            ConditionExpression=("execution_arn = :me AND #s = :generating AND "
                                 "(attribute_not_exists(generation_run) OR "
                                 "generation_run.token_sha256 <> :token)"),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":run": {"token_sha256": token_sha, "started_at": _now()},
                ":now": _now(), ":me": execution_arn, ":generating": "GENERATING",
                ":token": token_sha,
            },
        )  # fmt: skip
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        item = table.get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item") or {}
        if (item.get("generation_run") or {}).get("token_sha256") == token_sha:
            raise AlreadyRunning(job_id) from None
        raise ValueError(
            f"job {job_id} can't be generated: status {item.get('status')!r}, "
            f"owned by {'this' if item.get('execution_arn') == execution_arn else 'another'} "
            "execution"
        ) from None


# ---- running it ---------------------------------------------------------------------------------


def evidence_files(store: S3ArtifactStore, result: JobResult) -> list[dict[str, str]]:
    """The exact versions the evidence recorder seals: for a passed job the validated Terraform,
    its checks and the analyses behind it; otherwise the job report and the last checks."""
    attempts = result.report["attempts"]
    last = attempts[-1]["n"] if attempts else None
    keys = [REPORT_KEY]
    if last is not None:
        keys += [k for k in store.list(f"validation/attempt-{last}")
                 if k.rsplit("/", 1)[1] in ("report.json", "plan.json", "plan.txt")]  # fmt: skip
    if result.status == "succeeded":
        keys += store.list(folder(last)) + [ENRICHED, STANDARDS]
    elif store.exists(ENRICHED):
        keys.append(ENRICHED)
    return [store.describe(k) for k in sorted(set(keys))]


def outcome(store: S3ArtifactStore, result: JobResult) -> dict[str, Any]:
    """What the workflow and the job record get (small: no artifacts inline)."""
    r = result.report
    return {
        "status": result.status,
        "summary": r["summary"][:MAX_SUMMARY],
        "next_steps": r["next_steps"],
        "attempts": [
            {k: a[k] for k in ("n", "outcome", "passed", "error_categories")} for a in r["attempts"]
        ],  # fmt: skip
        "folder": next(
            (f"{store.prefix}{a['folder']}" for a in reversed(r["attempts"]) if a["passed"]), None
        ),  # fmt: skip
        "report_key": store.s3_key(REPORT_KEY),
        "errors": r["errors"][:10],
        "tokens": {k: int(v) for k, v in r["totals"].items() if k.endswith("tokens")},
        "finished_at": _now(),
        "evidence": evidence_files(store, result),
    }


def execute(job_id: str, deps: Deps) -> dict[str, Any]:
    """Run the orchestrator on the job; returns the outcome."""
    store = S3ArtifactStore(_env("ARTIFACTS_BUCKET"), job_id, client=deps.s3)
    alarm_topics = tuple(t for t in os.environ.get("ALARM_TOPIC_ARNS", "").split(",") if t)
    context = GenerationContext(
        deps.account_id or "000000000000",
        certificate_arn=os.environ.get("CERTIFICATE_ARN") or None,
        alarm_topic_arns=alarm_topics,
    )
    config = JobConfig(registry=deps.registry, context=context, kb=deps.kb, plan=True)
    result = deps.run_job(store, config, validator=deps.validator,
                          progress=lambda m: log.info(json.dumps({"job_id": job_id,
                                                                  "progress": m})),
                          **deps.extra)  # fmt: skip
    return outcome(store, result)


def _record(table: Any, job_id: str, execution_arn: str, generation: dict[str, Any]) -> None:
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET generation = :g, updated_at = :now",
        ConditionExpression="execution_arn = :me",
        ExpressionAttributeValues={":g": generation, ":now": _now(), ":me": execution_arn},
    )


def run_and_report(job_id: str, execution_arn: str, task_token: str, deps: Deps) -> None:
    """The background part: run the job, record it, and answer the workflow's task token."""
    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(deps.heartbeat_seconds):
            try:
                deps.sfn.send_task_heartbeat(taskToken=task_token)
            except Exception as e:  # the task timed out or was stopped: nothing to report to
                log.warning(json.dumps({"job_id": job_id, "heartbeat_failed": type(e).__name__}))

    beat = threading.Thread(target=heartbeat, name=f"heartbeat-{job_id}", daemon=True)
    beat.start()
    try:
        result = execute(job_id, deps)
        _record(deps.table, job_id, execution_arn, result)
        deps.sfn.send_task_success(taskToken=task_token, output=json.dumps(
            {k: v for k, v in result.items() if k != "evidence"}))  # fmt: skip
        log.info(json.dumps({"job_id": job_id, "event": "job_finished",
                             "status": result["status"]}))  # fmt: skip
    except Exception as e:
        log.exception("job %s couldn't run", job_id)
        cause = f"{type(e).__name__}: {e}"[:1000]
        try:
            _record(deps.table, job_id, execution_arn,
                    {"status": "failed", "summary": f"The agents couldn't run: {cause}",
                     "next_steps": [], "attempts": [], "errors": [cause],
                     "finished_at": _now(), "evidence": []})  # fmt: skip
        finally:
            deps.sfn.send_task_failure(taskToken=task_token, error="AgentRuntimeError",
                                       cause=cause)  # fmt: skip
    finally:
        stop.set()


def start(payload: dict[str, Any], deps: Deps, *, app: Any = None,
          background: bool = True) -> dict[str, Any]:  # fmt: skip
    """The entry point's work: check the payload, claim the job, start it, return at once."""
    try:
        job_id, execution_arn, task_token = (str(payload[k]) for k in
                                             ("job_id", "execution_arn", "task_token"))  # fmt: skip
    except KeyError as e:
        raise ValueError(f"payload needs {e.args[0]}") from None
    if not JOB_ID.match(job_id):
        raise ValueError(f"{job_id!r} is not a job id")
    try:
        claim(deps.table, job_id, execution_arn, task_token)
    except AlreadyRunning:
        return {"status": "already_running", "job_id": job_id}

    def work() -> None:
        task = app.add_async_task("generate", {"job_id": job_id}) if app else None
        try:
            run_and_report(job_id, execution_arn, task_token, deps)
        finally:
            if app:
                app.complete_async_task(task)

    if background:
        threading.Thread(target=work, name=f"job-{job_id}").start()
    else:
        work()
    return {"status": "started", "job_id": job_id}


# ---- the AgentCore app --------------------------------------------------------------------------


def create_app() -> Any:
    from bedrock_agentcore.runtime import BedrockAgentCoreApp

    app = BedrockAgentCoreApp()
    deps: dict[str, Deps] = {}

    @app.entrypoint
    def invoke(payload: dict[str, Any]) -> dict[str, Any]:
        if "deps" not in deps:  # AWS clients and the registry, once per session
            deps["deps"] = Deps.from_env()
        return start(payload, deps["deps"], app=app)

    return app


if __name__ == "__main__":
    create_app().run()
