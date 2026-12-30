"""Registry gate Lambda (DESIGN.md §4): the workflow's PackageTerraform state.

{job_id, execution_arn} -> {passed, job_id, attempt, zip_sha256, problems}

Runs after the agents report success and before the evidence is sealed:

1. Loads the job: owned by the calling execution, GENERATING, the outcome `succeeded`, with the
   folder of the passed attempt (jobs/<id>/terraform/attempt-<n>).
2. Reads every object in that folder (listed here, not taken from the job), the attempt's
   validation report and plan, the registry index, and each module zip used.
3. Runs the checks (registry_gate.gate). Always writes package/attempt-<n>/gate.json; when they
   pass, also the deterministic terraform.zip and manifest.json (every file's SHA-256 and S3
   version, the zip's hash, the modules and the registry index used).
4. Records `package` on the job and adds the files it wrote to generation.evidence, so the evidence
   recorder seals them: under `validation` if the gate passed, `closure` if not. A failed gate
   turns the outcome into needs_attention (reason registry_gate), so the job ends NEEDS_ATTENTION
   and the email lists the problems.

Idempotent: once `package` is recorded for the attempt, a retry returns it unchanged. Faults that
aren't the Terraform's (S3, DynamoDB, a malformed index) raise, and the workflow marks the job
FAILED.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from botocore.exceptions import ClientError

from registry_gate import gate

logger = logging.getLogger()
logger.setLevel(logging.INFO)

INDEX_KEY = "registry/index.json"
MAX_PROBLEMS = 50  # kept on the job record; gate.json has them all
FOLDER = re.compile(r"^jobs/(?P<job>[0-9a-f]{32})/terraform/attempt-(?P<n>[1-9]\d*)$")
MAX_FILE_BYTES = 5 * 1024 * 1024  # generated files are tens of KB; anything bigger is wrong


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@cache
def _table():
    return boto3.resource("dynamodb").Table(_env("JOBS_TABLE"))


@cache
def _s3():
    return boto3.client("s3")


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


def _json(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


# ---- S3 -----------------------------------------------------------------------------------------


def _missing(bucket: str, key: str, e: ClientError) -> bool:
    """Whether a failed read means the object doesn't exist. Without an unconditional
    s3:ListBucket, S3 answers a missing key with AccessDenied, not 404; a listing of that exact
    key (allowed by the prefix-scoped ListBucket) tells the two apart."""
    code = e.response.get("Error", {}).get("Code")
    if code in ("NoSuchKey", "404", "NotFound"):
        return True
    if code != "AccessDenied":
        return False
    listed = _s3().list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1).get("Contents", [])
    return not any(o["Key"] == key for o in listed)


def _get(bucket: str, key: str) -> tuple[bytes, str] | None:
    """(bytes, version id) of an object, or None if it doesn't exist."""
    try:
        obj = _s3().get_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if _missing(bucket, key, e):
            return None
        raise
    return obj["Body"].read(), obj.get("VersionId", "")


def _get_json(bucket: str, key: str) -> Any:
    found = _get(bucket, key)
    return json.loads(found[0]) if found else None


def _folder_files(bucket: str, folder: str) -> dict[str, tuple[bytes, str]]:
    """Every object directly under the folder, by relative name. Nested keys keep their path, so
    the gate rejects them as files the engine never writes."""
    prefix = f"{folder}/"
    files = {}
    for page in _s3().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if obj["Size"] > MAX_FILE_BYTES:
                raise ValueError(f"{obj['Key']} is {obj['Size']} bytes; generated files are small")
            found = _get(bucket, obj["Key"])
            if found is not None:
                files[obj["Key"][len(prefix) :]] = found
    return files


def _zip_sha256(key: str) -> str | None:
    bucket = _env("REGISTRY_BUCKET")
    try:
        body = _s3().get_object(Bucket=bucket, Key=key)["Body"]
    except ClientError as e:
        if _missing(bucket, key, e):
            return None
        raise
    digest = hashlib.sha256()
    for chunk in iter(lambda: body.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _put(bucket: str, key: str, data: bytes, content_type: str) -> dict[str, Any]:
    response = _s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)
    return {
        "key": key,
        "version_id": response.get("VersionId", ""),
        "sha256": gate.sha256(data),
        "size": len(data),
    }


# ---- the job ------------------------------------------------------------------------------------


def _load_job(job_id: str, execution_arn: str) -> dict[str, Any]:
    item = _table().get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    if item is None:
        raise ValueError(f"job {job_id} not found")
    if item.get("execution_arn") != execution_arn:
        raise ValueError(f"job {job_id} is owned by another execution")
    return _plain(item)


def _attempt(job: dict[str, Any]) -> tuple[str, int]:
    generation = job.get("generation") or {}
    folder = generation.get("folder") or ""
    match = FOLDER.match(folder)
    if not match or match["job"] != job["job_id"]:
        raise ValueError(f"job {job['job_id']}: {folder!r} is not a Terraform attempt of this job")
    return folder, int(match["n"])


def _answer(job_id: str, package: dict[str, Any]) -> dict[str, Any]:
    return {
        "passed": package["passed"],
        "job_id": job_id,
        "attempt": package["attempt"],
        "zip_sha256": package.get("zip_sha256"),
        "problems": package.get("problem_count", 0),
    }


def _record(
    job: dict[str, Any], execution_arn: str, package: dict[str, Any], evidence: list[dict[str, Any]]
) -> None:
    """One conditional write: the package, the files to seal and, if the gate failed, the new
    outcome. Only a job still waiting on this gate is changed."""
    names = {"#s": "status", "#gs": "status"}
    values: dict[str, Any] = {
        ":p": package,
        ":files": evidence,
        ":empty": [],
        ":now": _now(),
        ":me": execution_arn,
        ":generating": "GENERATING",
        ":succeeded": "succeeded",
    }
    sets = [
        "package = :p",
        "updated_at = :now",
        "generation.evidence = list_append(if_not_exists(generation.evidence, :empty), :files)",
    ]
    if not package["passed"]:
        sets += [
            "generation.#gs = :attention",
            "generation.reason = :reason",
            "generation.errors = list_append(if_not_exists(generation.errors, :empty), :err)",
        ]
        values |= {
            ":attention": "needs_attention",
            ":reason": "registry_gate",
            ":err": [
                f"registry gate: {package['problem_count']} problem(s); see {package['gate_key']}"
            ],
        }
    _table().update_item(
        Key={"job_id": job["job_id"]},
        UpdateExpression="SET " + ", ".join(sets),
        ConditionExpression=(
            "execution_arn = :me AND #s = :generating AND "
            "generation.#gs = :succeeded AND attribute_not_exists(package)"
        ),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


# ---- the gate -----------------------------------------------------------------------------------


def run(job: dict[str, Any], execution_arn: str) -> dict[str, Any]:
    job_id = job["job_id"]
    folder, n = _attempt(job)
    existing = job.get("package")
    if existing and existing.get("attempt") == n:
        return _answer(job_id, existing)  # a retry: already recorded
    if (
        job.get("status") != "GENERATING"
        or (job.get("generation") or {}).get("status") != "succeeded"
    ):
        raise ValueError(
            f"job {job_id} is {job.get('status')} with outcome "
            f"{(job.get('generation') or {}).get('status')!r}; nothing to gate"
        )

    bucket, registry = _env("ARTIFACTS_BUCKET"), _env("REGISTRY_BUCKET")
    index_found = _get(registry, INDEX_KEY)
    if index_found is None:
        raise RuntimeError(f"s3://{registry}/{INDEX_KEY} is missing")
    index_bytes, index_version = index_found
    index = json.loads(index_bytes)
    if index.get("bucket") != registry:
        raise gate.GateError(
            f"the registry index describes bucket {index.get('bucket')!r}, not {registry}"
        )

    files = _folder_files(bucket, folder)
    validation = f"jobs/{job_id}/validation/attempt-{n}"
    result = gate.check(
        {name: data for name, (data, _) in files.items()},
        index,
        plan=_get_json(bucket, f"{validation}/plan.json"),
        validation_report=_get_json(bucket, f"{validation}/report.json"),
        zip_sha256=_zip_sha256,
    )

    out = f"jobs/{job_id}/package/attempt-{n}"
    checked_at = _now()
    inputs = [
        {"name": name, "sha256": gate.sha256(data), "size": len(data), "version_id": vid}
        for name, (data, vid) in sorted(files.items())
    ]
    registry_used = {
        "bucket": registry,
        "index_key": INDEX_KEY,
        "index_version_id": index_version,
        "index_sha256": gate.sha256(index_bytes),
        "generated_at": index.get("generated_at", ""),
    }
    report = {
        "job_id": job_id,
        "attempt": n,
        "folder": folder,
        "checked_at": checked_at,
        **result.report(),
        "files": inputs,
        "registry": registry_used,
    }
    written = [_put(bucket, f"{out}/gate.json", _json(report), "application/json")]
    package: dict[str, Any] = {
        "attempt": n,
        "passed": result.passed,
        "checked_at": checked_at,
        "gate_key": written[0]["key"],
        "modules": len(result.modules),
        "problem_count": len(result.problems),
        "problems": [{k: v for k, v in p.items() if v} for p in report["problems"][:MAX_PROBLEMS]],
    }

    if result.passed:
        archive = gate.build_zip({name: data for name, (data, _) in files.items()})
        zipped = _put(bucket, f"{out}/terraform.zip", archive, "application/zip")
        manifest = {
            "job_id": job_id,
            "attempt": n,
            "folder": folder,
            "created_at": checked_at,
            "files": inputs,
            "zip": {
                "key": zipped["key"],
                "sha256": zipped["sha256"],
                "size": zipped["size"],
                "version_id": zipped["version_id"],
                "files": [f for f in gate.TERRAFORM_FILES if f in files],
            },
            "modules": result.modules,
            "registry": registry_used,
            "gate": {"key": written[0]["key"], "sha256": written[0]["sha256"]},
        }
        written += [
            zipped,
            _put(bucket, f"{out}/manifest.json", _json(manifest), "application/json"),
        ]
        package |= {
            "zip_key": zipped["key"],
            "zip_version_id": zipped["version_id"],
            "zip_sha256": zipped["sha256"],
            "zip_size": zipped["size"],
            "manifest_key": written[2]["key"],
        }

    evidence = [{k: w[k] for k in ("key", "version_id", "sha256")} for w in written]
    try:
        _record(job, execution_arn, package, evidence)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        again = _load_job(job_id, execution_arn).get("package")
        if again and again.get("attempt") == n:  # a concurrent retry got there first
            return _answer(job_id, again)
        raise
    _log(
        "registry_gate",
        job_id=job_id,
        attempt=n,
        passed=result.passed,
        problems=len(result.problems),
        modules=len(result.modules),
        zip_sha256=package.get("zip_sha256"),
    )
    return _answer(job_id, package)


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return run(_load_job(event["job_id"], event["execution_arn"]), event["execution_arn"])
