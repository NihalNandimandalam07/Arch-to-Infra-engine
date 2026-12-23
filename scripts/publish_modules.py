#!/usr/bin/env python3
"""Publish the approved modules to the registry bucket (DESIGN.md §10).

For every modules/<name>/ it checks the module, builds a reproducible zip and a Knowledge Base
document, then uploads:

    modules/<name>/<version>.zip    written once, never replaced (the bucket enforces this too)
    kb/<name>.md                    README + example inputs, for the Knowledge Base
    kb/<name>.md.metadata.json      module, version and IR types, for filtering searches
    registry/index.json             the catalogue, uploaded last

Nothing is uploaded unless every module passes its checks and no published version would change.

    BUCKET="$(terraform -chdir=infra output -raw registry_bucket_name)"

    # Build everything into build/registry/ and compare with the bucket; upload nothing:
    uv run scripts/publish_modules.py --dry-run --bucket "$BUCKET"

    # Publish:
    uv run scripts/publish_modules.py --bucket "$BUCKET"

    # Publish, then sync the module Knowledge Base and wait for it (infra/kb.tf):
    uv run scripts/publish_modules.py --bucket "$BUCKET" \\
        --kb-id "$(terraform -chdir=infra output -raw kb_id)" \\
        --data-source-id "$(terraform -chdir=infra output -raw kb_data_source_id)"

--dry-run without --bucket works offline. Credentials come from the usual AWS sources; with
`aws login` sessions, export them first:
    eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
MODULES_DIR = ROOT / "modules"
IR_SCHEMA = ROOT / "src/ir/schema.json"
DEFAULT_OUT = ROOT / "build/registry"
INDEX_KEY = "registry/index.json"
INDEX_VERSION = 1

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
NAME = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)+$")
REQUIRED_FILES = (
    "main.tf",
    "variables.tf",
    "outputs.tf",
    "versions.tf",
    "module.json",
    "README.md",
)
# The zip holds only what Terraform and a reader need: no tests, examples, lock files or caches.
ZIP_PATTERNS = ("*.tf", "module.json", "README.md")
# A fixed timestamp makes the zip depend only on the files' contents (1980-01-01 is zip's epoch).
ZIP_DATE = (1980, 1, 1, 0, 0, 0)


class PublishError(Exception):
    """A module failed its checks, or publishing would change a published version."""


# ---- reading and checking a module -------------------------------------------------------------


@dataclass
class Module:
    name: str
    version: str
    path: Path
    contract: dict[str, Any]
    zip_bytes: bytes = b""
    sha256: str = ""
    kb_doc: str = ""
    kb_metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def zip_key(self) -> str:
        return f"modules/{self.name}/{self.version}.zip"


def _ir_types() -> set[str]:
    schema = json.loads(IR_SCHEMA.read_text())
    return set(schema["$defs"]["resource"]["properties"]["type"]["enum"])


def _hcl_string(text: str, attribute: str) -> str | None:
    m = re.search(rf'^\s*{attribute}\s*=\s*"([^"]*)"', text, re.M)
    return m.group(1) if m else None


def check_module(path: Path, ir_types: set[str]) -> list[str]:
    """Everything that must hold before a module can be published. Returns the problems found."""
    problems = []
    for f in REQUIRED_FILES:
        if not (path / f).is_file():
            problems.append(f"missing {f}")
    if problems:
        return problems

    try:
        c = json.loads((path / "module.json").read_text())
    except json.JSONDecodeError as e:
        return [f"module.json is not valid JSON: {e}"]

    if c.get("name") != path.name:
        problems.append(f"module.json name {c.get('name')!r} differs from the folder {path.name!r}")
    if not NAME.match(path.name):
        problems.append(f"module name {path.name!r} must be lowercase words joined by hyphens")
    if not SEMVER.match(str(c.get("version", ""))):
        problems.append(f"version {c.get('version')!r} is not semver (MAJOR.MINOR.PATCH)")
    types = c.get("ir_types") or []
    if not types or not set(types) <= ir_types:
        problems.append(f"ir_types {types} must be a non-empty list of IR resource types")
    if not c.get("secure_defaults"):
        problems.append("secure_defaults is empty")
    if not isinstance(c.get("outputs"), dict) or not c["outputs"]:
        problems.append("outputs is empty")

    # module.json must say the same as versions.tf, since generated code relies on module.json.
    tf = c.get("terraform") or {}
    versions = (path / "versions.tf").read_text()
    if tf.get("required_version") != _hcl_string(versions, "required_version"):
        problems.append("terraform.required_version differs from versions.tf")
    aws = re.search(r'aws\s*=\s*\{[^}]*?version\s*=\s*"([^"]*)"', versions, re.S)
    if (tf.get("providers") or {}).get("aws") != (aws.group(1) if aws else None):
        problems.append("terraform.providers.aws differs from versions.tf")

    schema = c.get("inputs")
    try:
        Draft202012Validator.check_schema(schema)
    except Exception as e:  # noqa: BLE001 - any schema error is reported, not raised
        problems.append(f"inputs is not a valid JSON Schema: {getattr(e, 'message', e)}")
        return problems

    examples = sorted(path.glob("examples/*/inputs.json"))
    if not examples:
        problems.append("no examples/*/inputs.json")
    validator = Draft202012Validator(schema)
    for ex in examples:
        errors = [e.message for e in validator.iter_errors(json.loads(ex.read_text()))]
        if errors:
            problems.append(f"{ex.relative_to(path)} breaks the contract: {errors[0]}")
    return problems


# ---- building the artifacts --------------------------------------------------------------------


def zip_files(path: Path) -> list[Path]:
    files = {f for pattern in ZIP_PATTERNS for f in path.glob(pattern) if f.is_file()}
    return sorted(files, key=lambda f: f.name)


def build_zip(path: Path) -> bytes:
    """A reproducible zip: the same files always give the same bytes (and the same SHA-256)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in zip_files(path):
            info = zipfile.ZipInfo(f.name, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16  # a regular file, rw-r--r--
            info.create_system = 3  # Unix, so the permissions above are honoured
            z.writestr(info, f.read_bytes(), compresslevel=9)
    return buf.getvalue()


def source_url(bucket: str, region: str, key: str) -> str:
    return f"s3::https://{bucket}.s3.{region}.amazonaws.com/{key}"


def build_kb_doc(m: Module, source: str) -> str:
    """README plus example inputs: what the Knowledge Base searches to pick a module by meaning."""
    c = m.contract
    parts = [
        f"<!-- {m.name} {m.version}: generated by scripts/publish_modules.py -->",
        f"Module: {m.name} | Version: {m.version} | IR types: {', '.join(c['ir_types'])}",
        f"Source: {source}",
        "",
        (m.path / "README.md").read_text().strip(),
        "",
        "## Example inputs",
    ]
    for ex in sorted(m.path.glob("examples/*/inputs.json")):
        parts += ["", f"### {ex.parent.name}", "", "```json", ex.read_text().strip(), "```"]
    return "\n".join(parts) + "\n"


def build(path: Path, bucket: str, region: str) -> Module:
    c = json.loads((path / "module.json").read_text())
    m = Module(name=c["name"], version=c["version"], path=path, contract=c)
    m.zip_bytes = build_zip(path)
    m.sha256 = hashlib.sha256(m.zip_bytes).hexdigest()
    m.kb_doc = build_kb_doc(m, source_url(bucket, region, m.zip_key))
    m.kb_metadata = {
        "metadataAttributes": {"module": m.name, "version": m.version, "ir_types": c["ir_types"]}
    }
    return m


def index_entry(m: Module, bucket: str, region: str, published_at: str) -> dict[str, Any]:
    c = m.contract
    return {
        "source": source_url(bucket, region, m.zip_key),
        "sha256": m.sha256,
        "published_at": published_at,
        "ir_types": c["ir_types"],
        "terraform": c["terraform"],
        "description": c.get("description", ""),
        "secure_defaults": c["secure_defaults"],
        "inputs": c["inputs"],
        "outputs": c["outputs"],
        "notes": c.get("notes", ""),
    }


def _semver_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def build_index(
    modules: list[Module], previous: dict[str, Any] | None, bucket: str, region: str, now: str
) -> dict[str, Any]:
    """The new catalogue: every version ever published is kept; this run's versions are added."""
    catalogue: dict[str, Any] = json.loads(json.dumps((previous or {}).get("modules", {})))
    for m in modules:
        versions = catalogue.setdefault(m.name, {"versions": {}})["versions"]
        if m.version not in versions:
            versions[m.version] = index_entry(m, bucket, region, now)
    current = {m.name for m in modules}
    for name, entry in catalogue.items():
        entry["latest"] = max(entry["versions"], key=_semver_key)
        # A module removed from the repository stays installable for old jobs, but isn't offered.
        entry["withdrawn"] = name not in current
    by_type: dict[str, list[str]] = {}
    for name, entry in sorted(catalogue.items()):
        if entry["withdrawn"]:
            continue
        for t in entry["versions"][entry["latest"]]["ir_types"]:
            by_type.setdefault(t, []).append(name)
    return {
        "index_version": INDEX_VERSION,
        "generated_at": now,
        "bucket": bucket,
        "region": region,
        "modules": dict(sorted(catalogue.items())),
        "ir_type_index": dict(sorted(by_type.items())),
    }


def _same_catalogue(a: dict[str, Any] | None, b: dict[str, Any]) -> bool:
    strip = lambda d: {k: v for k, v in (d or {}).items() if k != "generated_at"}  # noqa: E731
    return strip(a) == strip(b)


# ---- the registry bucket -----------------------------------------------------------------------


class Registry:
    """The registry bucket. Reads are used by --dry-run too; writes only by publish()."""

    def __init__(self, bucket: str, region: str, s3: Any = None):
        import boto3  # only needed when a bucket is used

        self.bucket = bucket
        if s3 is None:
            try:
                creds = boto3.Session(region_name=region).get_credentials()
            except Exception as e:  # e.g. `aws login` sessions need botocore[crt]
                creds, reason = None, f" ({e.__class__.__name__})"
            else:
                reason = ""
            if creds is None:
                raise PublishError(
                    f"no usable AWS credentials{reason}. Run:\n"
                    '  eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE'
                )
            s3 = boto3.client("s3", region_name=region)
        self.s3 = s3

    def get(self, key: str) -> bytes | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def list(self, prefix: str) -> set[str]:
        keys = set()
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        ):
            keys |= {o["Key"] for o in page.get("Contents", [])}
        return keys

    def put(self, key: str, body: bytes, content_type: str, *, create_only: bool = False) -> None:
        extra: dict[str, Any] = {
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode(),
        }
        if create_only:
            extra["IfNoneMatch"] = "*"  # S3 refuses (412) if the object already exists
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, **extra
        )

    def delete(self, key: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=key)


# ---- the plan: what would change ---------------------------------------------------------------


@dataclass
class Plan:
    new: list[Module] = field(default_factory=list)  # zips to upload
    unchanged: list[Module] = field(default_factory=list)  # already published, same bytes
    conflicts: list[str] = field(default_factory=list)  # published with different bytes
    kb_put: list[str] = field(default_factory=list)
    kb_delete: list[str] = field(default_factory=list)
    index: dict[str, Any] = field(default_factory=dict)
    index_changed: bool = True


def plan(modules: list[Module], registry: Registry | None, region: str, now: str) -> Plan:
    p = Plan()
    previous = None
    kb_existing: dict[str, bytes | None] = {}
    if registry:
        raw = registry.get(INDEX_KEY)
        previous = json.loads(raw) if raw else None
        for key in registry.list("kb/"):
            kb_existing[key] = None

    for m in modules:
        published = registry.get(m.zip_key) if registry else None
        if published is None:
            p.new.append(m)
        elif hashlib.sha256(published).hexdigest() == m.sha256:
            p.unchanged.append(m)
        else:
            p.conflicts.append(
                f"{m.name} {m.version} is already published with different content. "
                f"Published versions never change: raise the version in modules/{m.name}/"
                "module.json to publish this change."
            )
        # The index must agree with the bucket: a listed version whose zip is gone means
        # something outside this script changed the registry. Stop rather than guess.
        listed = (previous or {}).get("modules", {}).get(m.name, {}).get("versions", {})
        if m.version in listed and published is None:
            p.conflicts.append(f"index.json lists {m.name} {m.version} but its zip is missing")

    wanted = {f"kb/{m.name}.md" for m in modules} | {
        f"kb/{m.name}.md.metadata.json" for m in modules
    }
    for m in modules:
        for key, body in _kb_objects(m).items():
            current = registry.get(key) if registry and key in kb_existing else None
            if current != body:
                p.kb_put.append(key)
    p.kb_delete = sorted(set(kb_existing) - wanted)

    bucket = registry.bucket if registry else "<registry-bucket>"
    p.index = build_index(modules, previous, bucket, region, now)
    p.index_changed = not _same_catalogue(previous, p.index)
    return p


def _kb_objects(m: Module) -> dict[str, bytes]:
    return {
        f"kb/{m.name}.md": m.kb_doc.encode(),
        f"kb/{m.name}.md.metadata.json": (json.dumps(m.kb_metadata, indent=2) + "\n").encode(),
    }


def _index_bytes(index: dict[str, Any]) -> bytes:
    return (json.dumps(index, indent=2) + "\n").encode()


# ---- the commands ------------------------------------------------------------------------------


def load_modules(modules_dir: Path, bucket: str, region: str) -> list[Module]:
    """Check every module, then build it. Any problem in any module stops everything."""
    ir_types = _ir_types()
    paths = sorted(p.parent for p in modules_dir.glob("*/module.json"))
    if not paths:
        raise PublishError(f"no modules found in {modules_dir}")
    problems = {p.name: check_module(p, ir_types) for p in paths}
    failed = {k: v for k, v in problems.items() if v}
    if failed:
        lines = [f"  {name}: {msg}" for name, msgs in failed.items() for msg in msgs]
        raise PublishError("modules failed their checks:\n" + "\n".join(lines))
    return [build(p, bucket, region) for p in paths]


def write_local(p: Plan, modules: list[Module], out: Path) -> None:
    """Everything the bucket would hold, under out/, for inspection."""
    for m in modules:
        target = out / m.zip_key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(m.zip_bytes)
        for key, body in _kb_objects(m).items():
            (out / key).parent.mkdir(parents=True, exist_ok=True)
            (out / key).write_bytes(body)
    (out / INDEX_KEY).parent.mkdir(parents=True, exist_ok=True)
    (out / INDEX_KEY).write_bytes(_index_bytes(p.index))


def publish(p: Plan, registry: Registry) -> None:
    """Upload in a safe order: zips, then KB documents, then the index that points at them."""
    if p.conflicts:
        raise PublishError("nothing was uploaded:\n  " + "\n  ".join(p.conflicts))
    for m in p.new:
        try:
            registry.put(m.zip_key, m.zip_bytes, "application/zip", create_only=True)
        except Exception as e:
            if "PreconditionFailed" in str(e):
                raise PublishError(
                    f"{m.zip_key} was published by someone else meanwhile; run again to compare"
                ) from e
            raise
    bodies = {k: v for m in p.new + p.unchanged for k, v in _kb_objects(m).items()}
    for key in p.kb_put:
        ctype = "application/json" if key.endswith(".json") else "text/markdown; charset=utf-8"
        registry.put(key, bodies[key], ctype)
    for key in p.kb_delete:
        registry.delete(key)
    if p.index_changed:
        registry.put(INDEX_KEY, _index_bytes(p.index), "application/json")


def report(p: Plan, modules: list[Module], dry_run: bool) -> str:
    verb = "would upload" if dry_run else "uploaded"
    rows = []
    for m in modules:
        if m in p.new:
            status = f"new ({verb})"
        elif m in p.unchanged:
            status = "already published, unchanged"
        else:
            status = "CONFLICT"
        rows.append(f"  {m.name:<20} {m.version:<8} {m.sha256[:12]}  {status}")
    lines = ["Modules:", *rows]
    if p.conflicts:
        lines += ["", "Conflicts (nothing is uploaded until these are fixed):"]
        lines += [f"  - {c}" for c in p.conflicts]
    lines += [
        "",
        f"Knowledge Base documents: {len(p.kb_put)} to write, {len(p.kb_delete)} to delete",
        f"registry/index.json: {'changed' if p.index_changed else 'unchanged'}",
    ]
    return "\n".join(lines)


# ---- the Knowledge Base sync -------------------------------------------------------------------


def sync_knowledge_base(
    agent: Any,
    kb_id: str,
    data_source_id: str,
    *,
    timeout_s: int = 900,
    poll_s: float = 10,
    sleep: Any = time.sleep,
) -> dict[str, Any]:
    """Start an ingestion job for the kb/ documents and wait for it to finish.

    Bedrock compares the documents with what it indexed before, so an unchanged document costs
    nothing. Raises PublishError if the job fails or any document fails to index.
    """
    job = agent.start_ingestion_job(
        knowledgeBaseId=kb_id,
        dataSourceId=data_source_id,
        description="scripts/publish_modules.py",
    )["ingestionJob"]
    waited = 0.0
    while job["status"] in ("STARTING", "IN_PROGRESS", "STOPPING"):
        if waited >= timeout_s:
            raise PublishError(
                f"Knowledge Base sync {job['ingestionJobId']} still {job['status']} after "
                f"{timeout_s}s; check it in the Bedrock console"
            )
        sleep(poll_s)
        waited += poll_s
        job = agent.get_ingestion_job(
            knowledgeBaseId=kb_id, dataSourceId=data_source_id, ingestionJobId=job["ingestionJobId"]
        )["ingestionJob"]
    stats = job.get("statistics", {})
    if job["status"] != "COMPLETE" or stats.get("numberOfDocumentsFailed", 0):
        reasons = "; ".join(job.get("failureReasons") or [])[:2000]
        raise PublishError(
            f"Knowledge Base sync {job['ingestionJobId']} ended {job['status']} with "
            f"{stats.get('numberOfDocumentsFailed', 0)} failed documents. {reasons}"
        )
    return job


def sync_report(job: dict[str, Any]) -> str:
    s = job.get("statistics", {})
    return (
        f"Knowledge Base sync {job['ingestionJobId']}: {job['status']}. "
        f"Scanned {s.get('numberOfDocumentsScanned', 0)}, "
        f"new {s.get('numberOfNewDocumentsIndexed', 0)}, "
        f"modified {s.get('numberOfModifiedDocumentsIndexed', 0)}, "
        f"deleted {s.get('numberOfDocumentsDeleted', 0)}, "
        f"failed {s.get('numberOfDocumentsFailed', 0)}."
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bucket", help="registry bucket (terraform output registry_bucket_name)")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--dry-run", action="store_true", help="build and compare; upload nothing")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where --dry-run writes files")
    ap.add_argument("--kb-id", help="also sync this Knowledge Base (terraform output kb_id)")
    ap.add_argument("--data-source-id", help="its data source (terraform output kb_data_source_id)")
    ap.add_argument("--modules-dir", type=Path, default=MODULES_DIR, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if not args.bucket and not args.dry_run:
        ap.error("--bucket is required (or use --dry-run to build offline)")
    if bool(args.kb_id) != bool(args.data_source_id):
        ap.error("--kb-id and --data-source-id go together")

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        modules = load_modules(args.modules_dir, args.bucket or "<registry-bucket>", args.region)
        registry = Registry(args.bucket, args.region) if args.bucket else None
        p = plan(modules, registry, args.region, now)
        print(report(p, modules, args.dry_run))
        if args.dry_run:
            write_local(p, modules, args.out)
            print(f"\nDry run: nothing uploaded. Files written to {args.out}")
            if args.kb_id:
                print("The Knowledge Base would be synced after publishing.")
            return 1 if p.conflicts else 0
        publish(p, registry)
        print("\nPublished.")
        if args.kb_id:
            import boto3

            agent = boto3.client("bedrock-agent", region_name=args.region)
            print("Syncing the Knowledge Base (this takes about a minute)...")
            print(sync_report(sync_knowledge_base(agent, args.kb_id, args.data_source_id)))
    except PublishError as e:
        print(f"\nError: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
