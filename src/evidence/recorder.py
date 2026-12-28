"""Evidence recorder Lambda (DESIGN.md §13.1). The only writer to the evidence bucket.

Called by the job workflow at each checkpoint with {"job_id", "execution_arn", "checkpoint"}.
For each file the checkpoint covers it:
  1. copies it server-side from the artifacts bucket (exact object version) to the same key in
     the evidence bucket, **only if that key is absent** (If-None-Match: *);
  2. asks S3 for a SHA-256 checksum of the copy and compares it with the hash recorded when the
     file was produced (e.g. by Ingest). A mismatch fails the job;
then writes a per-checkpoint manifest (jobs/<id>/manifest/<seq>-<checkpoint>.json) and records
it on the job. The evidence bucket's default Object Lock retention locks every object as it is
written.

Retries are safe: if a key already exists (an earlier attempt got that far), the existing object's
checksum must equal the expected one, otherwise it's treated as tampering and the job fails.
"""

import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Fixed order, so manifests sort in workflow order.
CHECKPOINT_SEQ = {"intake": 1, "review": 2, "validation": 3, "decision": 4, "closure": 5}


class EvidenceMismatch(Exception):  # noqa: N818 - named for what it means in the workflow
    """Evidence doesn't match what was expected: a hash differs, or a key holds other content."""


@dataclass(frozen=True)
class CopySpec:
    key: str  # same key in both buckets
    version_id: str  # exact artifacts-bucket version to seal
    sha256: str  # expected hex digest, recorded when the file was produced


@dataclass(frozen=True)
class DocumentSpec:
    key: str  # evidence-bucket key
    body: bytes  # deterministic content, so a retry produces identical bytes


# --- AWS clients and helpers ----------------------------------------------------------------


def _env(name: str) -> str:
    value = os.environ.get(name)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@cache
def _s3():
    return boto3.client("s3")


@cache
def _table():
    return boto3.resource("dynamodb").Table(_env("JOBS_TABLE"))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def _is_precondition_failed(exc: ClientError) -> bool:
    return _error_code(exc) in ("PreconditionFailed", "412")


def _hex(checksum_b64: str | None, key: str) -> str:
    if not checksum_b64 or "-" in checksum_b64:  # missing, or a multipart composite checksum
        raise EvidenceMismatch(f"no full-object SHA-256 checksum for {key}")
    return base64.b64decode(checksum_b64).hex()


def _plain(value: Any) -> Any:
    """DynamoDB values -> JSON-safe values (Decimal -> int/float)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _canonical_json(data: Any) -> bytes:
    return json.dumps(data, indent=2, sort_keys=True).encode()


# --- what each checkpoint records -----------------------------------------------------------


def _intake_plan(job: dict[str, Any]) -> tuple[list[CopySpec], list[DocumentSpec]]:
    ingest = job.get("ingest")
    if job.get("status") != "INGESTED" or not ingest:
        raise ValueError(f"job {job['job_id']} is not INGESTED; nothing to record for intake")
    copies = [
        CopySpec(ingest["source_key"], ingest["source_version_id"], ingest["sha256"]),
        CopySpec(
            ingest["normalized_key"],
            ingest["normalized_version_id"],
            ingest["normalized_sha256"],
        ),
    ]
    # The request as accepted: who asked, for what, with which deployment settings.
    snapshot = {
        k: _plain(job[k])
        for k in ("job_id", "requester", "created_at", "filename", "deployment", "ingest")
        if k in job
    }
    documents = [DocumentSpec(f"jobs/{job['job_id']}/intake/job.json", _canonical_json(snapshot))]
    return copies, documents


def _review_plan(job: dict[str, Any]) -> tuple[list[CopySpec], list[DocumentSpec]]:
    """What the engineer was shown, what they decided, and (if accepted) the IR they approved."""
    review, extraction = job.get("review"), job.get("extraction")
    if job.get("status") not in ("REVIEWED", "REJECTED") or not review or not extraction:
        raise ValueError(f"job {job['job_id']} has no completed review to record")
    copies = [
        CopySpec(extraction["ir_key"], extraction["ir_version_id"], extraction["ir_sha256"]),
        CopySpec(review["record_key"], review["record_version_id"], review["record_sha256"]),
    ]
    if review.get("ir_key"):  # accepted: the reviewed IR
        copies.append(CopySpec(review["ir_key"], review["ir_version_id"], review["ir_sha256"]))
    snapshot = {
        k: _plain(job[k]) for k in ("job_id", "status", "review_request", "review") if k in job
    }
    documents = [DocumentSpec(f"jobs/{job['job_id']}/review/job.json", _canonical_json(snapshot))]
    return copies, documents


def _generation_plan(job: dict[str, Any], statuses: tuple[str, ...], name: str
                     ) -> tuple[list[CopySpec], list[DocumentSpec]]:  # fmt: skip
    """The files the agent runtime recorded on the job (exact versions and hashes), and a
    snapshot of the outcome."""
    generation = job.get("generation")
    if job.get("status") != "GENERATING" or not generation:
        raise ValueError(f"job {job['job_id']} has no generation outcome to record")
    if generation.get("status") not in statuses:
        raise ValueError(f"job {job['job_id']}: generation {generation.get('status')!r} isn't "
                         f"recorded under {name}")  # fmt: skip
    prefix = f"jobs/{job['job_id']}/"
    copies = []
    for f in generation.get("evidence") or []:
        if not f["key"].startswith(prefix):  # never seal another job's files
            raise ValueError(f"{f['key']} is not a file of job {job['job_id']}")
        copies.append(CopySpec(f["key"], f["version_id"], f["sha256"]))
    snapshot = {
        "job_id": job["job_id"],
        "generation": {k: _plain(v) for k, v in generation.items()
                       if k not in ("evidence", "notified_at", "message_id")},
    }  # fmt: skip
    documents = [DocumentSpec(f"{prefix}{name}/job.json", _canonical_json(snapshot))]
    return copies, documents


def _validation_plan(job: dict[str, Any]) -> tuple[list[CopySpec], list[DocumentSpec]]:
    """A passed job: the validated Terraform, its plan and checks, and the analyses behind it."""
    return _generation_plan(job, ("succeeded",), "validation")


def _closure_plan(job: dict[str, Any]) -> tuple[list[CopySpec], list[DocumentSpec]]:
    """A job that needs attention or failed: the job report and the last checks."""
    return _generation_plan(job, ("needs_attention", "failed"), "closure")


PLANS = {"intake": _intake_plan, "review": _review_plan, "validation": _validation_plan,
         "closure": _closure_plan}  # fmt: skip


# --- recording ------------------------------------------------------------------------------


def _record_copy(spec: CopySpec) -> dict[str, Any]:
    evidence, artifacts = _env("EVIDENCE_BUCKET"), _env("ARTIFACTS_BUCKET")
    try:
        result = _s3().copy_object(
            Bucket=evidence,
            Key=spec.key,
            CopySource={"Bucket": artifacts, "Key": spec.key, "VersionId": spec.version_id},
            IfNoneMatch="*",
            ChecksumAlgorithm="SHA256",
        )
        checksum, version_id, existed = (
            result["CopyObjectResult"].get("ChecksumSHA256"),
            result.get("VersionId"),
            False,
        )
    except ClientError as exc:
        if not _is_precondition_failed(exc):
            raise
        head = _s3().head_object(Bucket=evidence, Key=spec.key, ChecksumMode="ENABLED")
        checksum, version_id, existed = head.get("ChecksumSHA256"), head.get("VersionId"), True

    actual = _hex(checksum, spec.key)
    if actual != spec.sha256:
        what = "existing evidence" if existed else "copy"
        raise EvidenceMismatch(f"{what} of {spec.key} has sha256 {actual}, expected {spec.sha256}")
    return {
        "key": spec.key,
        "source_version_id": spec.version_id,
        "evidence_version_id": version_id,
        "sha256": actual,
        "kind": "copy",
    }


def _record_document(spec: DocumentSpec) -> dict[str, Any]:
    evidence = _env("EVIDENCE_BUCKET")
    expected = hashlib.sha256(spec.body).hexdigest()
    try:
        result = _s3().put_object(
            Bucket=evidence,
            Key=spec.key,
            Body=spec.body,
            ContentType="application/json",
            IfNoneMatch="*",
            ChecksumAlgorithm="SHA256",
        )
        checksum, version_id = result.get("ChecksumSHA256"), result.get("VersionId")
    except ClientError as exc:
        if not _is_precondition_failed(exc):
            raise
        head = _s3().head_object(Bucket=evidence, Key=spec.key, ChecksumMode="ENABLED")
        checksum, version_id = head.get("ChecksumSHA256"), head.get("VersionId")

    actual = _hex(checksum, spec.key)
    if actual != expected:
        raise EvidenceMismatch(f"{spec.key} has sha256 {actual}, expected {expected}")
    return {
        "key": spec.key,
        "evidence_version_id": version_id,
        "sha256": actual,
        "kind": "document",
    }


def _write_manifest(key: str, manifest: dict[str, Any]) -> str | None:
    """Write the manifest once. On retry, accept an existing one that lists the same files."""
    evidence = _env("EVIDENCE_BUCKET")
    try:
        return (
            _s3()
            .put_object(
                Bucket=evidence,
                Key=key,
                Body=_canonical_json(manifest),
                ContentType="application/json",
                IfNoneMatch="*",
                ChecksumAlgorithm="SHA256",
            )
            .get("VersionId")
        )
    except ClientError as exc:
        if not _is_precondition_failed(exc):
            raise
    existing_obj = _s3().get_object(Bucket=evidence, Key=key)
    existing = json.loads(existing_obj["Body"].read())

    def summary(m):
        return sorted((f["key"], f["sha256"]) for f in m.get("files", []))

    if summary(existing) != summary(manifest):
        raise EvidenceMismatch(f"manifest {key} already exists with different files")
    return existing_obj.get("VersionId")


def _mark_job(job_id: str, execution_arn: str, checkpoint: str, record: dict[str, Any]) -> None:
    table = _table()
    condition = {
        "ConditionExpression": "execution_arn = :me",
        "ExpressionAttributeValues": {":me": execution_arn},
    }
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET evidence = if_not_exists(evidence, :empty)",
        ConditionExpression=condition["ConditionExpression"],
        ExpressionAttributeValues={**condition["ExpressionAttributeValues"], ":empty": {}},
    )
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET evidence.#cp = :record, updated_at = :now",
        ConditionExpression=condition["ConditionExpression"],
        ExpressionAttributeNames={"#cp": checkpoint},
        ExpressionAttributeValues={
            **condition["ExpressionAttributeValues"],
            ":record": record,
            ":now": _now(),
        },
    )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    job_id, execution_arn = event["job_id"], event["execution_arn"]
    checkpoint = event["checkpoint"]
    if checkpoint not in PLANS:
        raise ValueError(f"unknown checkpoint {checkpoint!r}")

    job = _table().get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    if job is None:
        raise ValueError(f"job {job_id} not found")
    if job.get("execution_arn") != execution_arn:
        raise ValueError(f"job {job_id} is owned by another execution")

    copies, documents = PLANS[checkpoint](job)
    files = [_record_copy(c) for c in copies] + [_record_document(d) for d in documents]

    seq = CHECKPOINT_SEQ[checkpoint]
    manifest_key = f"jobs/{job_id}/manifest/{seq:02d}-{checkpoint}.json"
    recorded_at = _now()
    manifest = {
        "job_id": job_id,
        "checkpoint": checkpoint,
        "sequence": seq,
        "recorded_at": recorded_at,
        "execution_arn": execution_arn,
        "files": files,
    }
    manifest_version = _write_manifest(manifest_key, manifest)

    record = {
        "manifest_key": manifest_key,
        "manifest_version_id": manifest_version,
        "files": len(files),
        "recorded_at": recorded_at,
    }
    record = {k: v for k, v in record.items() if v is not None}
    _mark_job(job_id, execution_arn, checkpoint, record)
    logger.info(json.dumps({"event": "evidence_recorded", "job_id": job_id, **record}))
    return {"job_id": job_id, "checkpoint": checkpoint, **record}
