"""Generation Lambda (DESIGN.md §4). Called by the job workflow with one of two actions.

start {action, job_id, execution_arn, task_token}
    The ExecuteAgents state (lambda:invoke.waitForTaskToken). Marks the job GENERATING and
    invokes the AgentCore runtime (agents.runtime) with the task token, which starts the job and
    returns at once. The workflow then waits until the runtime calls SendTaskSuccess (with the
    outcome) or SendTaskFailure, or the heartbeat stops. Safe to retry: the runtime starts a job
    only once per task token.

complete {action, job_id, execution_arn}
    After the agents finish. Sets the job's final status from the outcome the runtime recorded
    on the job (`generation`): GENERATED, NEEDS_ATTENTION or FAILED, and emails the outcome
    through SNS (once). Idempotent.

Both actions act only on a job owned by the calling execution.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

FINAL = {"succeeded": "GENERATED", "needs_attention": "NEEDS_ATTENTION", "failed": "FAILED"}


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@cache
def _table():
    return boto3.resource("dynamodb").Table(_env("JOBS_TABLE"))


@cache
def _agentcore():
    return boto3.client("bedrock-agentcore")


@cache
def _sns():
    return boto3.client("sns")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _log(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def _load_job(job_id: str, execution_arn: str) -> dict[str, Any]:
    item = _table().get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    if item is None:
        raise ValueError(f"job {job_id} not found")
    if item.get("execution_arn") != execution_arn:
        raise ValueError(f"job {job_id} is owned by another execution")
    return _plain(item)


def session_id(job_id: str) -> str:
    """One AgentCore session per job (the API needs at least 33 characters)."""
    return f"a2i-generation-{job_id}".ljust(33, "0")


# ---- start --------------------------------------------------------------------------------------


def _start(job: dict[str, Any], execution_arn: str, task_token: str) -> dict[str, Any]:
    job_id = job["job_id"]
    if job["status"] not in ("REVIEWED", "GENERATING"):
        raise ValueError(f"job {job_id} is {job['status']}; it cannot be generated")
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET #s = :generating, updated_at = :now",
        ConditionExpression="execution_arn = :me AND #s IN (:reviewed, :generating)",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":generating": "GENERATING", ":reviewed": "REVIEWED",
                                   ":now": _now(), ":me": execution_arn},
    )  # fmt: skip
    response = _agentcore().invoke_agent_runtime(
        agentRuntimeArn=_env("AGENT_RUNTIME_ARN"),
        qualifier=_env("AGENT_RUNTIME_QUALIFIER", "DEFAULT"),
        runtimeSessionId=session_id(job_id),
        contentType="application/json",
        accept="application/json",
        payload=json.dumps({"job_id": job_id, "execution_arn": execution_arn,
                            "task_token": task_token}).encode(),
    )  # fmt: skip
    body = response["response"].read()
    answer = json.loads(body) if body else {}
    if answer.get("status") not in ("started", "already_running"):
        raise RuntimeError(f"the agent runtime didn't start job {job_id}: {body[:300]!r}")
    _log("generation_started", job_id=job_id, runtime=answer.get("status"))
    return {"status": "GENERATING", "job_id": job_id, "runtime": answer.get("status")}


# ---- complete -----------------------------------------------------------------------------------


def subject(job: dict[str, Any], status: str) -> str:
    what = {"GENERATED": "Terraform ready", "NEEDS_ATTENTION": "Needs attention",
            "FAILED": "Generation failed"}[status]  # fmt: skip
    name = (job.get("deployment") or {}).get("name_prefix") or job.get("filename") or "job"
    return f"[a2i] {what}: {name} ({job['job_id'][:8]})"[:100]


def _gate_lines(package: dict[str, Any] | None) -> list[str]:
    """What the registry gate found (registry_gate.handler), if it ran."""
    if not package:
        return []
    if package.get("passed"):
        return [f"Registry gate: passed ({package.get('modules', 0)} module calls, all approved "
                f"registry entries at pinned versions).", ""]  # fmt: skip
    lines = [f"The registry gate stopped this Terraform ({package.get('problem_count', 0)} "
             "problem(s)):"]  # fmt: skip
    for p in package.get("problems", []):
        where = " ".join(x for x in (p.get("file"), p.get("block")) if x)
        lines.append(f"  - [{p.get('check')}] {where + ': ' if where else ''}{p.get('message')}")
    if package.get("problem_count", 0) > len(package.get("problems", [])):
        lines.append(f"  (all of them: s3://{_env('ARTIFACTS_BUCKET', '')}/{package['gate_key']})")
    return [*lines, ""]


def body(job: dict[str, Any], status: str, generation: dict[str, Any]) -> str:
    lines = [
        f"Job {job['job_id']}: {status}",
        "",
        *_gate_lines(job.get("package")),
        generation.get("summary", ""),
        "",
    ]
    attempts = generation.get("attempts", [])
    if attempts:
        lines.append("Attempts:")
        for a in attempts:
            verdict = (
                "passed every check"
                if a.get("passed")
                else (f"failed ({', '.join(a.get('error_categories') or []) or a.get('outcome')})")
            )
            lines.append(f"  {a['n']}. {verdict}")
        lines.append("")
    if generation.get("next_steps"):
        lines.append("Next steps:")
        lines += [f"  - {s}" for s in generation["next_steps"]]
        lines.append("")
    bucket = _env("ARTIFACTS_BUCKET", "")
    if generation.get("folder"):
        lines.append(f"Terraform: s3://{bucket}/{generation['folder']}/")
    if generation.get("report_key"):
        lines.append(f"Job report: s3://{bucket}/{generation['report_key']}")
    package = job.get("package") or {}
    if package.get("zip_key"):
        lines.append(f"Package: s3://{bucket}/{package['zip_key']}")
        lines.append(f"Package SHA-256: {package['zip_sha256']}")
    lines.append(f"Status: GET {_env('API_URL', '')}/jobs/{job['job_id']}")
    return "\n".join(lines)


def _complete(job: dict[str, Any], execution_arn: str) -> dict[str, Any]:
    job_id = job["job_id"]
    generation = job.get("generation")
    if not generation:
        raise ValueError(f"job {job_id} has no recorded generation outcome")
    status = FINAL[generation["status"]]
    if job["status"] not in ("GENERATING", status):
        raise ValueError(f"job {job_id} is {job['status']}; it cannot become {status}")
    if job["status"] == "GENERATING":
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET #s = :status, updated_at = :now",
            ConditionExpression="execution_arn = :me AND #s = :generating",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":status": status, ":now": _now(), ":me": execution_arn,
                                       ":generating": "GENERATING"},
        )  # fmt: skip
    if not generation.get("notified_at"):
        response = _sns().publish(TopicArn=_env("NOTIFY_TOPIC_ARN"), Subject=subject(job, status),
                                  Message=body(job, status, generation))  # fmt: skip
        _table().update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET generation.notified_at = :at, generation.message_id = :id",
            ConditionExpression="execution_arn = :me",
            ExpressionAttributeValues={":at": _now(), ":id": response.get("MessageId"),
                                       ":me": execution_arn},
        )  # fmt: skip
    _log("generation_completed", job_id=job_id, status=status)
    return {"status": status, "job_id": job_id}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    action = event.get("action")
    job = _load_job(event["job_id"], event["execution_arn"])
    if action == "start":
        return _start(job, event["execution_arn"], event["task_token"])
    if action == "complete":
        return _complete(job, event["execution_arn"])
    raise ValueError(f"unknown action {action!r}")
