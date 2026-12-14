"""Extraction Lambda (DESIGN.md §4): called by Step Functions after intake evidence is sealed.

Input: {"job_id", "execution_arn"}

Steps:
  1. Load the job. It must be owned by this execution and INGESTED. If it is already EXTRACTED
     by this execution (a Step Functions retry after success), return the stored result
     without calling the model again.
  2. Read exactly the normalised PNG version recorded by Ingest, and check its SHA-256.
  3. Ask Claude (Anthropic Messages API on Amazon Bedrock) to call `record_architecture`
     with the groups, resources, links and questions it sees.
  4. Assemble the IR: the handler sets ir_version, job_id, stage, source and deployment.
  5. Validate against the IR schema and semantic rules. On errors, send them back to the
     model once and ask for a corrected call.
  6. Screen every text field taken from the diagram with Bedrock Guardrails (prompt attacks).
  7. Write jobs/<id>/ir/extracted.json and jobs/<id>/ir/extraction.json; mark the job EXTRACTED.

Returns {"status": "EXTRACTED" | "FAILED", ...}. A diagram that cannot be turned into a valid IR
is not an error: the job is marked FAILED with a reason code and the workflow ends cleanly.
Throttling, timeouts and other unexpected problems raise, and the state machine records them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import anthropic
import boto3
from anthropic import AnthropicBedrockMantle

from extraction.prompt import SYSTEM_PROMPT, retry_text, user_text
from extraction.tool_schema import TOOL_NAME, tool_definition
from ir.validate import validate_ir

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_ATTEMPTS = 2  # one call plus one correction round
MAX_ERRORS_SENT = 40
GUARDRAIL_BATCH = 50  # text blocks per ApplyGuardrail call


class ExtractionFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@cache
def _table():
    return boto3.resource("dynamodb").Table(_env("JOBS_TABLE"))


@cache
def _s3():
    return boto3.client("s3")


@cache
def _bedrock_runtime():
    return boto3.client("bedrock-runtime")


@cache
def _claude() -> AnthropicBedrockMantle:
    return AnthropicBedrockMantle(
        aws_region=_env("AWS_REGION", "us-east-1"),
        timeout=float(_env("MODEL_TIMEOUT_SECONDS", "300")),
        max_retries=2,
    )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def _plain(value: Any) -> Any:
    """DynamoDB values -> plain JSON values (Decimal -> int/float)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _canonical(value: Any) -> bytes:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False).encode()


# --- model call ------------------------------------------------------------------------------


@dataclass
class ModelResult:
    tool_input: dict[str, Any] | None
    content: list[Any]
    stop_reason: str | None
    usage: dict[str, int]
    request_id: str | None


def _call_model(messages: list[dict[str, Any]]) -> ModelResult:
    with _claude().messages.stream(
        model=_env("MODEL_ID", "anthropic.claude-sonnet-5"),
        max_tokens=int(_env("MAX_OUTPUT_TOKENS", "32000")),
        system=SYSTEM_PROMPT,
        thinking={"type": "adaptive"},
        output_config={"effort": _env("MODEL_EFFORT", "high")},
        tools=[tool_definition()],
        tool_choice={"type": "auto"},  # forcing a tool is rejected by newer models (DESIGN §8)
        cache_control={"type": "ephemeral"},  # a correction round re-reads the cached prefix
        messages=messages,
    ) as stream:
        message = stream.get_final_message()
        request_id = stream.request_id  # the final message object doesn't carry it
    tool_input = next(
        (b.input for b in message.content if b.type == "tool_use" and b.name == TOOL_NAME), None
    )
    u = message.usage
    usage = {  # input_tokens excludes cached tokens, which are reported separately
        "input_tokens": u.input_tokens or 0,
        "cache_write_tokens": getattr(u, "cache_creation_input_tokens", None) or 0,
        "cache_read_tokens": getattr(u, "cache_read_input_tokens", None) or 0,
        "output_tokens": u.output_tokens or 0,
    }
    return ModelResult(tool_input, list(message.content), message.stop_reason, usage, request_id)


def _tool_use_id(content: list[Any]) -> str | None:
    return next((b.id for b in content if b.type == "tool_use" and b.name == TOOL_NAME), None)


# --- IR assembly and validation --------------------------------------------------------------


def _assemble(job: dict[str, Any], tool_input: dict[str, Any], extracted_at: str) -> dict[str, Any]:
    ingest = job["ingest"]
    return {
        "ir_version": "1.0",
        "job_id": job["job_id"],
        "stage": "extracted",
        "source": {
            "diagram_uri": f"s3://{_env('ARTIFACTS_BUCKET')}/{ingest['source_key']}",
            "diagram_sha256": ingest["sha256"],
            "media_type": ingest["media_type"],
            "page": 1,
            "extracted_at": extracted_at,
            "extraction_model": f"bedrock:{_env('MODEL_ID', 'anthropic.claude-sonnet-5')}",
        },
        "deployment": job["deployment"],
        "groups": tool_input.get("groups", []),
        "resources": tool_input.get("resources", []),
        "links": tool_input.get("links", []),
        "questions": tool_input.get("questions", []),
    }


def _split(issues: list[Any]) -> tuple[list[Any], list[Any]]:
    return (
        [i for i in issues if i.severity == "error"],
        [i for i in issues if i.severity != "error"],
    )


def _describe(issue: Any) -> str:
    return f"{issue.path} [{issue.code}] {issue.message}"


# --- guardrail -------------------------------------------------------------------------------


def _diagram_texts(ir: dict[str, Any]) -> list[tuple[str, str]]:
    """Every text field that came from the diagram or the model, as (JSON pointer, text)."""
    out: list[tuple[str, str]] = []
    for coll in ("groups", "resources", "links", "questions"):
        for i, item in enumerate(ir.get(coll, [])):
            for field in ("label", "rationale", "text", "suggested_answer"):
                if isinstance(item.get(field), str) and item[field].strip():
                    out.append((f"/{coll}/{i}/{field}", item[field]))
            for j, option in enumerate(item.get("options", []) or []):
                out.append((f"/{coll}/{i}/options/{j}", option))
            ev = item.get("evidence") or {}
            if isinstance(ev.get("text"), str) and ev["text"].strip():
                out.append((f"/{coll}/{i}/evidence/text", ev["text"]))
            props = item.get("properties") or {}
            for field in ("role", "icon_description", "metric"):
                if isinstance(props.get(field), str) and props[field].strip():
                    out.append((f"/{coll}/{i}/properties/{field}", props[field]))
    return out


def _guardrail_intervenes(texts: list[str]) -> bool:
    response = _bedrock_runtime().apply_guardrail(
        guardrailIdentifier=_env("GUARDRAIL_ID"),
        guardrailVersion=_env("GUARDRAIL_VERSION"),
        source="INPUT",
        content=[{"text": {"text": t}} for t in texts],
    )
    return response.get("action") == "GUARDRAIL_INTERVENED"


def _screen(ir: dict[str, Any]) -> dict[str, Any]:
    """Run diagram text through the guardrail. Raises ExtractionFailed naming the fields."""
    fields = _diagram_texts(ir)
    flagged: list[str] = []
    for start in range(0, len(fields), GUARDRAIL_BATCH):
        batch = fields[start : start + GUARDRAIL_BATCH]
        if _guardrail_intervenes([t for _, t in batch]):
            # Rare path: find which fields triggered it, one call each.
            flagged += [path for path, text in batch if _guardrail_intervenes([text])]
            if not flagged:  # only the combination triggered it
                flagged.append(f"{batch[0][0]} .. {batch[-1][0]}")
    if flagged:
        raise ExtractionFailed(
            "prompt_attack_detected",
            "diagram text was blocked by the prompt-attack guardrail: " + ", ".join(flagged[:10]),
        )
    return {"fields_screened": len(fields), "action": "NONE"}


# --- job state -------------------------------------------------------------------------------


def _finish(job_id: str, execution_arn: str, status: str, field: str, value: dict) -> None:
    _table().update_item(
        Key={"job_id": job_id},
        UpdateExpression=f"SET #s = :status, {field} = :value, updated_at = :now",
        ConditionExpression="execution_arn = :me AND #s = :ingested",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":status": status,
            ":value": value,
            ":me": execution_arn,
            ":ingested": "INGESTED",
            ":now": _now(),
        },
    )


def _load_image(ingest: dict[str, Any]) -> bytes:
    obj = _s3().get_object(
        Bucket=_env("ARTIFACTS_BUCKET"),
        Key=ingest["normalized_key"],
        VersionId=ingest["normalized_version_id"],
    )
    data = obj["Body"].read()
    if hashlib.sha256(data).hexdigest() != ingest["normalized_sha256"]:
        raise RuntimeError("normalized.png does not match the SHA-256 recorded by Ingest")
    return data


# --- handler ---------------------------------------------------------------------------------


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    job_id, execution_arn = event["job_id"], event["execution_arn"]
    item = _table().get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    if item is None:
        raise ValueError(f"job {job_id} not found")
    job = _plain(item)
    if job.get("execution_arn") != execution_arn:
        raise ValueError(f"job {job_id} is owned by another execution")
    if job.get("status") == "EXTRACTED" and job.get("extraction"):
        return {"status": "EXTRACTED", "job_id": job_id, "extraction": job["extraction"]}
    if job.get("status") != "INGESTED":
        raise ValueError(f"job {job_id} is {job.get('status')}, expected INGESTED")

    try:
        result = _extract(job)
    except ExtractionFailed as exc:
        failure = {"code": exc.code, "message": exc.message[:1000], "stage": "extraction"}
        _finish(job_id, execution_arn, "FAILED", "failure", failure)
        _log("extraction_failed", job_id=job_id, **failure)
        return {"status": "FAILED", "job_id": job_id, "failure": failure}

    _finish(job_id, execution_arn, "EXTRACTED", "extraction", result)
    _log("extraction_completed", job_id=job_id, **result)
    return {"status": "EXTRACTED", "job_id": job_id, "extraction": result}


def _extract(job: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    image = _load_image(job["ingest"])
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.standard_b64encode(image).decode(),
                    },
                },
                {"type": "text", "text": user_text(job["deployment"])},
            ],
        }
    ]

    usage = dict.fromkeys(
        ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens"), 0
    )
    request_ids: list[str] = []
    attempts_log: list[dict[str, Any]] = []
    ir, warnings = None, []
    extracted_at = _now()

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            res = _call_model(messages)
        except anthropic.BadRequestError as exc:  # not retryable: our request is wrong
            raise ExtractionFailed("model_request_rejected", str(exc)[:500]) from exc
        for k in usage:
            usage[k] += res.usage.get(k, 0)
        if res.request_id:
            request_ids.append(res.request_id)

        if res.stop_reason == "refusal":
            raise ExtractionFailed("model_refused", "the model declined to process this diagram")
        if res.stop_reason == "max_tokens":
            raise ExtractionFailed(
                "extraction_truncated", "the diagram produced more output than the token limit"
            )

        if res.tool_input is None:
            errors = [f"No {TOOL_NAME} call was made. Call the tool with the complete result."]
            attempts_log.append(
                {
                    "attempt": attempt,
                    "stop_reason": res.stop_reason,
                    "errors": 1,
                    "error_codes": ["no_tool_call"],
                }
            )
            messages += [
                {"role": "assistant", "content": res.content},
                {"role": "user", "content": [{"type": "text", "text": retry_text(errors)}]},
            ]
            continue

        ir = _assemble(job, res.tool_input, extracted_at)
        errors_found, warnings = _split(validate_ir(ir))
        attempts_log.append(
            {
                "attempt": attempt,
                "stop_reason": res.stop_reason,
                "errors": len(errors_found),
                # which rules failed, so a correction round can be explained afterwards
                "error_codes": sorted({e.code for e in errors_found}),
            }
        )
        if not errors_found:
            break
        _log(
            "extraction_invalid",
            job_id=job["job_id"],
            attempt=attempt,
            errors=[_describe(e) for e in errors_found[:MAX_ERRORS_SENT]],
        )
        messages += [
            {"role": "assistant", "content": res.content},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": _tool_use_id(res.content),
                        "is_error": True,
                        "content": retry_text(
                            [_describe(e) for e in errors_found[:MAX_ERRORS_SENT]]
                        ),
                    }
                ],
            },
        ]
        ir = None

    if ir is None:
        raise ExtractionFailed(
            "extraction_invalid",
            f"no valid architecture after {MAX_ATTEMPTS} attempts; see the extraction logs",
        )

    guardrail = _screen(ir)

    prefix = f"jobs/{job['job_id']}/ir"
    body = _canonical(ir)
    put = _s3().put_object(
        Bucket=_env("ARTIFACTS_BUCKET"),
        Key=f"{prefix}/extracted.json",
        Body=body,
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )
    questions = ir["questions"]
    summary = {
        "ir_key": f"{prefix}/extracted.json",
        "ir_version_id": put.get("VersionId"),
        "ir_sha256": hashlib.sha256(body).hexdigest(),
        "model": _env("MODEL_ID", "anthropic.claude-sonnet-5"),
        "attempts": len(attempts_log),
        "groups": len(ir["groups"]),
        "resources": len(ir["resources"]),
        "links": len(ir["links"]),
        "questions": len(questions),
        "blocking_questions": sum(1 for q in questions if q["severity"] == "blocking"),
        "low_confidence": sum(
            1 for r in ir["resources"] + ir["links"] if r.get("confidence", 1) < 0.7
        ),
        "warnings": len(warnings),
        **usage,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "extracted_at": extracted_at,
    }
    summary = {k: v for k, v in summary.items() if v is not None}

    _s3().put_object(
        Bucket=_env("ARTIFACTS_BUCKET"),
        Key=f"{prefix}/extraction.json",
        Body=_canonical(
            {
                **summary,
                "attempt_log": attempts_log,
                "request_ids": request_ids,
                "warnings_detail": [
                    {"code": w.code, "path": w.path, "message": w.message} for w in warnings
                ],
                "guardrail": guardrail,
            }
        ),
        ContentType="application/json",
        ChecksumAlgorithm="SHA256",
    )
    return summary
