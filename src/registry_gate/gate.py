"""The registry gate's checks (DESIGN.md §4, §12). Pure: no AWS calls, so every rule is tested.

The gate is the last thing between the agents and the approver. It trusts nothing the agents
recorded about their own work (generation.json is hashed, never read for decisions). It reads the
Terraform files themselves, parses them with a real HCL parser and checks:

    files           only the files the engine writes, and the ones it always writes
    parse           every .tf file parses
    blocks          only terraform, provider, variable, output, locals and module blocks: no
                    `resource` or `data` (some data sources run programs at plan time), no
                    import/moved/removed/check, no backend or cloud settings
    providers       only hashicorp/aws, with a version limit that has an upper bound
    module_sources  every module `source` is exactly an approved registry entry (same bucket,
                    module and pinned version), not withdrawn, with no `version` argument
    module_zips     each module zip used still has the SHA-256 recorded when it was published
    validation      validation passed, and Terraform's own reading of the configuration (the
                    plan's `configuration`) has the same module calls and sources and no root
                    resources

    result = check(files, index, plan=plan, validation_report=report, zip_sha256=lookup)
    result.passed, result.report()
    package = build_zip(files)      # deterministic: the same files always give the same bytes

The registry index is read here directly rather than through tools.registry, so the gate shares no
code with the generator it checks.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

import hcl2

INDEX_VERSION = 1  # the registry index format this gate understands (scripts/publish_modules.py)

TERRAFORM_FILES = ("main.tf", "outputs.tf", "providers.tf", "variables.tf", "versions.tf")
REQUIRED_FILES = frozenset({"main.tf", "providers.tf", "versions.tf"})
METADATA_FILES = frozenset({"generation.json"})  # hashed into the manifest, not in the zip

ALLOWED_BLOCKS = frozenset({"terraform", "provider", "variable", "output", "locals", "module"})
TERRAFORM_SETTINGS = frozenset({"required_version", "required_providers"})
PROVIDER_NAME, PROVIDER_SOURCE = "aws", "hashicorp/aws"
PLAN_PROVIDER = "registry.terraform.io/hashicorp/aws"

CHECKS = ("files", "parse", "blocks", "providers", "module_sources", "module_zips", "validation")

# Labels each block type takes. Others (disallowed anyway) are labelled on a best-effort basis.
LABELS = {
    "terraform": 0,
    "locals": 0,
    "provider": 1,
    "variable": 1,
    "output": 1,
    "module": 1,
    "resource": 2,
    "data": 2,
}
_META = frozenset(
    {"__is_block__", "__comments__", "__inline_comments__", "__start_line__", "__end_line__"}
)

ZIP_DATE = (2020, 1, 1, 0, 0, 0)  # fixed, so the zip's bytes depend only on the files


class GateError(ValueError):
    """The gate can't run (a bad registry index): an engine fault, not a Terraform problem."""


@dataclass(frozen=True)
class Problem:
    check: str
    message: str
    file: str = ""
    block: str = ""


@dataclass(frozen=True)
class Approved:
    """One published module version, as the registry index lists it."""

    module: str
    version: str
    source: str
    sha256: str
    key: str  # its object key in the registry bucket
    withdrawn: bool


@dataclass
class GateResult:
    problems: list[Problem]
    modules: list[dict[str, str]]  # each module call: key, file, module, version, source, sha256

    @property
    def passed(self) -> bool:
        return not self.problems

    def report(self) -> dict[str, Any]:
        failed = {p.check for p in self.problems}
        return {
            "passed": self.passed,
            "checks": [{"check": c, "passed": c not in failed} for c in CHECKS],
            "problems": [asdict(p) for p in self.problems],
            "modules": self.modules,
        }


# ---- the registry index ------------------------------------------------------------------------


def approved_sources(index: Mapping[str, Any]) -> dict[str, Approved]:
    """Every published module version by its exact `source` string."""
    if index.get("index_version") != INDEX_VERSION:
        raise GateError(
            f"registry index_version {index.get('index_version')!r} is not {INDEX_VERSION}"
        )
    try:
        prefix = f"s3::https://{index['bucket']}.s3.{index['region']}.amazonaws.com/"
        approved = {}
        for name, entry in index["modules"].items():
            for version, v in entry["versions"].items():
                source = v["source"]
                if not source.startswith(prefix):
                    raise GateError(f"{name} {version}: its source is not in the registry bucket")
                approved[source] = Approved(
                    name,
                    version,
                    source,
                    v["sha256"],
                    source[len(prefix) :],
                    bool(entry.get("withdrawn")),
                )
    except (KeyError, TypeError, AttributeError) as e:
        raise GateError(f"the registry index is malformed: {e!r}") from None
    return approved


# ---- reading HCL -------------------------------------------------------------------------------


def literal(value: Any) -> str | None:
    """The text of a plain quoted string; None for anything else (an expression, a template, a
    heredoc, escapes). The gate only accepts sources it can compare byte for byte."""
    if isinstance(value, str) and len(value) >= 2 and value[0] == value[-1] == '"':
        inner = value[1:-1]
        # A quoted string never holds a raw newline: the parser shows a heredoc this way.
        if not inner.startswith("<<") and not any(
            s in inner for s in ("${", "%{", "\\", '"', "\n")
        ):
            return inner
    return None


def _label(raw: str) -> str:
    return raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] == '"' else raw


def _split(entry: Any, count: int | None) -> tuple[list[str], Any]:
    """A parsed block's labels and body."""
    labels, body = [], entry
    for _ in range(count if count is not None else 3):
        if not isinstance(body, dict):
            break
        keys = [k for k in body if k not in _META]
        if len(keys) != 1 or not isinstance(body[keys[0]], dict):
            break
        if count is None and not keys[0].startswith('"'):
            break  # best effort for unknown blocks: only quoted labels
        labels.append(_label(keys[0]))
        body = body[keys[0]]
    return labels, body


def blocks(doc: Mapping[str, Any]) -> list[tuple[str, list[str], Any]]:
    """(type, labels, body) for each top-level block, in order."""
    out = []
    for block_type, entries in doc.items():
        if block_type in _META:
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            labels, body = _split(entry, LABELS.get(block_type))
            out.append((block_type, labels, body))
    return out


def _name(block_type: str, labels: list[str]) -> str:
    return ".".join([block_type, *labels])


def _attrs(body: Any) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k not in _META} if isinstance(body, dict) else {}


def parse(name: str, data: bytes) -> tuple[dict[str, Any] | None, Problem | None]:
    try:
        return hcl2.loads(data.decode("utf-8")), None
    except UnicodeDecodeError:
        return None, Problem("parse", "the file is not UTF-8 text", file=name)
    except Exception as e:  # any parser failure fails the gate (closed)
        first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        return None, Problem("parse", f"the file doesn't parse as HCL: {first[:200]}", file=name)


# ---- the checks --------------------------------------------------------------------------------


def check(
    files: Mapping[str, bytes],
    index: Mapping[str, Any],
    *,
    plan: Mapping[str, Any] | None,
    validation_report: Mapping[str, Any] | None,
    zip_sha256: Callable[[str], str | None],
) -> GateResult:
    """Run every check. `files` maps file name to bytes for everything in the attempt folder;
    `zip_sha256(key)` hashes a module zip in the registry bucket (None if it's missing)."""
    approved = approved_sources(index)
    problems: list[Problem] = []
    modules: list[dict[str, str]] = []

    # files
    for name in sorted(set(files) - set(TERRAFORM_FILES) - METADATA_FILES):
        problems.append(
            Problem(
                "files",
                "the engine never writes this file; Terraform could load it, so it isn't allowed",
                file=name,
            )
        )
    for name in sorted(REQUIRED_FILES - set(files)):
        problems.append(Problem("files", "this file is missing", file=name))

    # parse
    docs: dict[str, dict[str, Any]] = {}
    for name in TERRAFORM_FILES:
        if name in files:
            doc, problem = parse(name, files[name])
            if problem:
                problems.append(problem)
            else:
                docs[name] = doc  # type: ignore[assignment]

    # blocks, providers, module_sources
    required_providers: dict[str, Any] = {}
    sources: dict[str, str | None] = {}
    for name, doc in docs.items():
        for block_type, labels, body in blocks(doc):
            block = _name(block_type, labels)
            if block_type not in ALLOWED_BLOCKS:
                problems.append(
                    Problem(
                        "blocks",
                        f"`{block_type}` blocks aren't allowed: all infrastructure must "
                        "come from an approved module",
                        file=name,
                        block=block,
                    )
                )
                continue
            if block_type == "terraform":
                for setting, value in _attrs(body).items():
                    if setting not in TERRAFORM_SETTINGS:
                        problems.append(
                            Problem(
                                "blocks",
                                f"the terraform block may not set `{setting}`",
                                file=name,
                                block=block,
                            )
                        )
                    elif setting == "required_providers":
                        for entry in value if isinstance(value, list) else [value]:
                            required_providers.update(_attrs(entry))
            elif block_type == "provider" and labels != [PROVIDER_NAME]:
                problems.append(
                    Problem(
                        "providers",
                        f"only the {PROVIDER_NAME} provider is allowed",
                        file=name,
                        block=block,
                    )
                )
            elif block_type == "module":
                key = labels[0] if labels else "?"
                attrs = _attrs(body)
                source = literal(attrs.get("source"))
                sources[key] = source
                found = approved.get(source) if source else None
                if "version" in attrs:
                    problems.append(
                        Problem(
                            "module_sources",
                            "a module from the registry is "
                            "pinned by its source, not a `version` argument",
                            file=name,
                            block=block,
                        )
                    )
                if found is None:
                    shown = source if source is not None else attrs.get("source")
                    problems.append(
                        Problem(
                            "module_sources",
                            f"source {shown!r} is not an approved registry entry "
                            "at a pinned version",
                            file=name,
                            block=block,
                        )
                    )
                    continue
                if found.withdrawn:
                    problems.append(
                        Problem(
                            "module_sources",
                            f"{found.module} is withdrawn from the registry",
                            file=name,
                            block=block,
                        )
                    )
                modules.append(
                    {
                        "key": key,
                        "file": name,
                        "module": found.module,
                        "version": found.version,
                        "source": found.source,
                        "sha256": found.sha256,
                    }
                )

    _check_providers(required_providers, problems, parsed="versions.tf" in docs)

    # module_zips: each distinct module version once
    seen: set[str] = set()
    for m in modules:
        if m["source"] in seen:
            continue
        seen.add(m["source"])
        actual = zip_sha256(approved[m["source"]].key)
        if actual is None:
            problems.append(
                Problem(
                    "module_zips",
                    f"{m['module']} {m['version']} is missing from the registry bucket",
                    block=f"module.{m['key']}",
                )
            )
        elif actual != m["sha256"]:
            problems.append(
                Problem(
                    "module_zips",
                    f"{m['module']} {m['version']} has changed "
                    "since it was published (SHA-256 differs)",
                    block=f"module.{m['key']}",
                )
            )

    # validation
    all_parsed = len(docs) == sum(1 for n in TERRAFORM_FILES if n in files)
    _check_validation(plan, validation_report, sources if all_parsed else None, problems)

    return GateResult(problems, sorted(modules, key=lambda m: m["key"]))


def _check_providers(required: dict[str, Any], problems: list[Problem], *, parsed: bool) -> None:
    if not parsed:
        return  # versions.tf is missing or unparseable: already reported
    if set(required) != {PROVIDER_NAME}:
        problems.append(
            Problem(
                "providers",
                f"required_providers must list exactly "
                f"{PROVIDER_NAME}, found {sorted(required) or 'none'}",
                file="versions.tf",
            )
        )
    spec = required.get(PROVIDER_NAME)
    if spec is None:
        return
    spec = _attrs(spec)
    if literal(spec.get("source")) != PROVIDER_SOURCE:
        problems.append(
            Problem(
                "providers",
                f"the {PROVIDER_NAME} provider must come from {PROVIDER_SOURCE}",
                file="versions.tf",
            )
        )
    version = literal(spec.get("version")) or ""
    if "<" not in version:
        problems.append(
            Problem(
                "providers",
                f"the {PROVIDER_NAME} provider needs a version limit with an upper bound",
                file="versions.tf",
            )
        )


def _check_validation(
    plan: Mapping[str, Any] | None,
    report: Mapping[str, Any] | None,
    sources: dict[str, str | None] | None,
    problems: list[Problem],
) -> None:
    if not report or report.get("passed") is not True:
        problems.append(Problem("validation", "validation didn't pass for this attempt"))
    if not plan:
        problems.append(Problem("validation", "validation left no plan to compare against"))
        return
    config = plan.get("configuration") or {}
    root = config.get("root_module") or {}
    for r in root.get("resources") or []:
        problems.append(
            Problem(
                "validation",
                "Terraform sees a resource outside any module",
                block=str(r.get("address", "?")),
            )
        )
    for key, p in sorted((config.get("provider_config") or {}).items()):
        if p.get("full_name") != PLAN_PROVIDER:
            problems.append(
                Problem(
                    "validation", f"Terraform configures provider {p.get('full_name')!r}", block=key
                )
            )
    if sources is None:
        return  # some file didn't parse: comparing calls would only repeat that
    planned = {k: v.get("source") for k, v in (root.get("module_calls") or {}).items()}
    if planned != sources:
        for key in sorted(set(planned) | set(sources)):
            if planned.get(key) != sources.get(key):
                problems.append(
                    Problem(
                        "validation",
                        f"Terraform's plan reads module.{key} as "
                        f"{planned.get(key)!r}, the files say {sources.get(key)!r}",
                        block=f"module.{key}",
                    )
                )


# ---- the package -------------------------------------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_zip(files: Mapping[str, bytes]) -> bytes:
    """The Terraform files (what Terraform loads) in a zip whose bytes depend only on them:
    sorted names, fixed timestamps and permissions."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name in TERRAFORM_FILES:
            if name in files:
                info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                info.create_system = 3  # Unix, whatever the build machine
                z.writestr(info, files[name])
    return out.getvalue()
