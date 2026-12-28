"""A job's artifacts: the only place agents read from and write to (DESIGN.md §8.1, §12).

Keys are paths inside one job, e.g. "ir/reviewed.json", "analysis/architecture.json",
"terraform/attempt-1/main.tf". The store refuses anything outside the job: absolute paths, "..",
backslashes, and top-level folders other than ARTIFACT_PREFIXES.

    store = LocalArtifactStore("build/jobs", "job-01example0001")
    store.write_json("analysis/architecture.json", {...})   # refuses to overwrite by default
    store.read_json("ir/reviewed.json")

LocalArtifactStore keeps the job in a folder (runs on your machine, and in tests). Step 6 adds an
S3 store with the same methods, for AgentCore.

artifact_tools() gives an agent read/write tools limited to the folders it may touch.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Protocol

ARTIFACT_PREFIXES = ("ir", "analysis", "terraform", "validation", "runs")
KEY = re.compile(r"^[a-z]+(/[A-Za-z0-9][A-Za-z0-9._-]{0,127}){1,4}$")
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")  # the IR's job_id pattern; no dots or slashes
MAX_READ_BYTES = 400_000  # an agent never needs more than this in one read


class ArtifactError(ValueError):
    """A key outside the job, a missing artifact, or an overwrite that wasn't allowed."""


def check_key(key: str) -> str:
    """The key, if it names a file inside the job's allowed folders."""
    if not isinstance(key, str) or not KEY.match(key) or ".." in key.split("/"):
        raise ArtifactError(
            f"{key!r} is not an artifact key: use a relative path like analysis/architecture.json"
        )
    if key.split("/", 1)[0] not in ARTIFACT_PREFIXES:
        raise ArtifactError(f"{key!r}: artifacts live under {', '.join(ARTIFACT_PREFIXES)}")
    return key


def _under(key: str, prefixes: tuple[str, ...]) -> bool:
    return any(key == p or key.startswith(p.rstrip("/") + "/") for p in prefixes)


def dumps(value: Any) -> str:
    """JSON as the store writes it: indented, keys in the producer's order, newline at the end."""
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


class ArtifactStore(Protocol):
    job_id: str

    def write_text(self, key: str, text: str, *, overwrite: bool = False) -> str: ...
    def read_text(self, key: str) -> str: ...
    def exists(self, key: str) -> bool: ...
    def list(self, prefix: str = "") -> list[str]: ...

    def write_json(self, key: str, value: Any, *, overwrite: bool = False) -> str: ...
    def read_json(self, key: str) -> Any: ...


class LocalArtifactStore:
    """A job's artifacts in <root>/<job_id>/."""

    def __init__(self, root: str | Path, job_id: str):
        if not JOB_ID.match(job_id):
            raise ArtifactError(f"{job_id!r} is not a job id")
        self.job_id = job_id
        self.path = Path(root).resolve() / job_id

    def _file(self, key: str) -> Path:
        path = (self.path / check_key(key)).resolve()
        if self.path not in path.parents:  # a symlink pointing outside the job
            raise ArtifactError(f"{key!r} resolves outside the job folder")
        return path

    def write_text(self, key: str, text: str, *, overwrite: bool = False) -> str:
        """Write an artifact; returns its SHA-256. Existing artifacts need overwrite=True."""
        path = self._file(key)
        if path.exists() and not overwrite:
            raise ArtifactError(f"{key} already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def read_text(self, key: str) -> str:
        path = self._file(key)
        if not path.is_file():
            raise ArtifactError(f"{key} doesn't exist")
        return path.read_text(encoding="utf-8")

    def exists(self, key: str) -> bool:
        return self._file(key).is_file()

    def list(self, prefix: str = "") -> list[str]:
        """Keys under a prefix (a folder like "analysis" or "terraform/attempt-1"), sorted."""
        if not self.path.exists():
            return []
        keys = sorted(
            p.relative_to(self.path).as_posix() for p in self.path.rglob("*") if p.is_file()
        )
        # Only artifact keys: skips e.g. terraform/attempt-1/.terraform/ (terraform init's cache).
        return [
            k
            for k in keys
            if KEY.match(k)
            and k.split("/", 1)[0] in ARTIFACT_PREFIXES
            and (not prefix or _under(k, (prefix,)))
        ]

    def write_json(self, key: str, value: Any, *, overwrite: bool = False) -> str:
        return self.write_text(key, dumps(value), overwrite=overwrite)

    def read_json(self, key: str) -> Any:
        try:
            return json.loads(self.read_text(key))
        except json.JSONDecodeError as e:
            raise ArtifactError(f"{key} is not JSON: {e}") from None


class S3ArtifactStore:
    """A job's artifacts in s3://<bucket>/jobs/<job_id>/ (the engine's artifacts bucket).

    The same methods as LocalArtifactStore. Write-once uses S3's conditional write
    (If-None-Match), so two writers can never silently replace each other's file. Every write
    asks S3 for a SHA-256 checksum, and `written` keeps each key's version id and hash, which
    is what the evidence recorder needs to seal the exact version (DESIGN.md §13.1).
    """

    def __init__(self, bucket: str, job_id: str, *, client: Any = None, root: str = "jobs"):
        if not JOB_ID.match(job_id):
            raise ArtifactError(f"{job_id!r} is not a job id")
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.bucket, self.job_id, self.client = bucket, job_id, client
        self.prefix = f"{root}/{job_id}/"
        self.written: dict[str, dict[str, str]] = {}

    def s3_key(self, key: str) -> str:
        return self.prefix + check_key(key)

    def _missing(self, error: Exception) -> bool:
        code = getattr(error, "response", {}).get("Error", {}).get("Code", "")
        return code in ("NoSuchKey", "404", "NotFound")

    def write_text(self, key: str, text: str, *, overwrite: bool = False) -> str:
        data = text.encode("utf-8")
        extra = {} if overwrite else {"IfNoneMatch": "*"}
        try:
            put = self.client.put_object(
                Bucket=self.bucket, Key=self.s3_key(key), Body=data,
                ContentType="application/json" if key.endswith(".json") else "text/plain",
                ChecksumAlgorithm="SHA256", **extra,
            )  # fmt: skip
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if code in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
                raise ArtifactError(f"{key} already exists") from None
            raise
        sha = hashlib.sha256(data).hexdigest()
        self.written[key] = {"key": self.s3_key(key), "version_id": put.get("VersionId", ""),
                             "sha256": sha}  # fmt: skip
        return sha

    def read_text(self, key: str) -> str:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=self.s3_key(key))["Body"]
        except Exception as e:
            if self._missing(e):
                raise ArtifactError(f"{key} doesn't exist") from None
            raise
        return body.read().decode("utf-8")

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self.s3_key(key))
        except Exception as e:
            if self._missing(e):
                return False
            raise
        return True

    def list(self, prefix: str = "") -> list[str]:
        keys = []
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self.prefix + (prefix.rstrip("/") + "/" if prefix else "")
        )
        for page in pages:
            keys += [o["Key"][len(self.prefix):] for o in page.get("Contents", [])]  # fmt: skip
        return sorted(k for k in keys if KEY.match(k) and k.split("/", 1)[0] in ARTIFACT_PREFIXES)

    def describe(self, key: str) -> dict[str, str]:
        """The current version of an artifact as the evidence recorder seals it."""
        head = self.client.head_object(Bucket=self.bucket, Key=self.s3_key(key),
                                       ChecksumMode="ENABLED")  # fmt: skip
        checksum = head.get("ChecksumSHA256") or ""
        if not checksum or "-" in checksum:
            raise ArtifactError(f"{key} has no full-object SHA-256 checksum")
        import base64

        return {"key": self.s3_key(key), "version_id": head.get("VersionId", ""),
                "sha256": base64.b64decode(checksum).hex()}  # fmt: skip

    def write_json(self, key: str, value: Any, *, overwrite: bool = False) -> str:
        return self.write_text(key, dumps(value), overwrite=overwrite)

    def read_json(self, key: str) -> Any:
        try:
            return json.loads(self.read_text(key))
        except json.JSONDecodeError as e:
            raise ArtifactError(f"{key} is not JSON: {e}") from None


# ---- tools for agents ---------------------------------------------------------------------------


def artifact_tools(
    store: ArtifactStore, *, read: tuple[str, ...], write: tuple[str, ...] = ()
) -> list[Any]:
    """read_artifact / list_artifacts (and write_artifact if `write`) for one agent.

    `read` and `write` are the folders (or exact keys) the agent may touch. Writes never
    overwrite: an agent that needs a new version writes a new key.
    """
    from agents.tools import ToolFailure, make_tool

    def allowed(key: str, prefixes: tuple[str, ...], verb: str) -> str:
        try:
            check_key(key)
        except ArtifactError as e:
            raise ToolFailure(str(e)) from None
        if not _under(key, prefixes):
            raise ToolFailure(f"you may not {verb} {key}; allowed: {', '.join(prefixes)}")
        return key

    def read_artifact(key: str) -> dict[str, Any]:
        try:
            text = store.read_text(allowed(key, read, "read"))
        except ArtifactError as e:  # missing: the model should know
            raise ToolFailure(str(e)) from None
        if len(text.encode()) > MAX_READ_BYTES:
            raise ToolFailure(f"{key} is larger than {MAX_READ_BYTES} bytes")
        return {"key": key, "content": text}

    def list_artifacts(prefix: str) -> dict[str, Any]:
        if prefix and not any(_under(prefix, (p,)) or _under(p, (prefix,)) for p in read):
            raise ToolFailure(f"you may not list {prefix}; allowed: {', '.join(read)}")
        return {"keys": [k for k in store.list(prefix) if _under(k, read)]}

    def write_artifact(key: str, content: str) -> dict[str, Any]:
        try:
            sha = store.write_text(allowed(key, write, "write"), content)
        except ArtifactError as e:  # e.g. already exists
            raise ToolFailure(str(e)) from None
        return {"key": key, "sha256": sha}

    key_schema = {"type": "string", "description": "e.g. analysis/architecture.json"}
    tools = [
        make_tool(
            "read_artifact",
            f"Read one of this job's artifacts. Readable: {', '.join(read)}.",
            {"type": "object", "properties": {"key": key_schema}, "required": ["key"]},
            read_artifact,
        ),
        make_tool(
            "list_artifacts",
            "List this job's artifact keys under a folder (empty string for all you may read).",
            {
                "type": "object",
                "properties": {"prefix": {"type": "string"}},
                "required": ["prefix"],
            },
            list_artifacts,
        ),
    ]
    if write:
        tools.append(
            make_tool(
                "write_artifact",
                f"Write a new artifact (never overwrites). Writable: {', '.join(write)}.",
                {
                    "type": "object",
                    "properties": {"key": key_schema, "content": {"type": "string"}},
                    "required": ["key", "content"],
                },
                write_artifact,
            )
        )
    return tools
