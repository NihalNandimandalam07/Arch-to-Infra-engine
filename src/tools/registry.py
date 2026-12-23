"""The Approved Module Registry, as the agents and tools see it (DESIGN.md §9, §10).

registry/index.json in the registry bucket is the single source of truth for what may be used in
generated Terraform: each module version's exact `source`, SHA-256, IR types and input schema.
scripts/publish_modules.py writes it; this module only reads it.

    reg = Registry.from_s3(bucket)              # or Registry.from_file(path) offline
    reg.get("data-rds")                         # the latest version of a module
    reg.for_ir_type("rds_instance")             # which modules can build an IR type
    reg.get("data-rds").validate_inputs({...})  # check a module call before generating it
    registry_lookup(reg, module="data-rds")     # the agent tool: a JSON-ready answer

The Knowledge Base (kb_search.py) helps choose a module by meaning; this registry decides what
is valid. Nothing here trusts search results.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from ir import load_schema

INDEX_KEY = "registry/index.json"
INDEX_VERSION = 1  # the index format this reader understands (scripts/publish_modules.py)
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class RegistryError(LookupError):
    """A lookup that can't be answered: unknown module, version or IR type, or a bad index.

    `code` is a short machine-readable reason, returned to the agent with the message.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def ir_types() -> set[str]:
    """Every resource type the IR schema allows."""
    return set(load_schema()["$defs"]["resource"]["properties"]["type"]["enum"])


def _semver(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


@dataclass(frozen=True)
class ModuleVersion:
    """One published, immutable version of an approved module."""

    name: str
    version: str
    source: str
    sha256: str
    ir_types: tuple[str, ...]
    terraform: dict[str, Any]
    description: str
    secure_defaults: tuple[str, ...]
    inputs: dict[str, Any] = field(repr=False)
    outputs: dict[str, str] = field(repr=False)
    notes: str = ""
    withdrawn: bool = False

    @cached_property
    def _validator(self) -> Draft202012Validator:
        return Draft202012Validator(self.inputs)

    def validate_inputs(self, inputs: dict[str, Any]) -> list[dict[str, str]]:
        """Problems with a module call's inputs, per the module's contract. Empty means valid.

        Each problem is {"path": "database.engine", "message": "..."}, sorted by path, so the
        agent can fix them one by one. The module checks again at plan time; this catches
        mistakes before any Terraform is written.
        """
        problems = [
            {
                "path": ".".join(str(p) for p in e.absolute_path) or "(top level)",
                "message": e.message,
            }
            for e in self._validator.iter_errors(inputs)
        ]
        return sorted(problems, key=lambda p: (p["path"], p["message"]))

    def summary(self) -> dict[str, Any]:
        """What an agent needs to choose between modules (no schema)."""
        return {
            "module": self.name,
            "version": self.version,
            "ir_types": list(self.ir_types),
            "description": self.description,
        }

    def details(self) -> dict[str, Any]:
        """Everything an agent needs to write a correct call to this module version."""
        return {
            **self.summary(),
            "source": self.source,
            "sha256": self.sha256,
            "terraform": self.terraform,
            "secure_defaults": list(self.secure_defaults),
            "inputs_schema": self.inputs,
            "required_inputs": list(self.inputs.get("required", [])),
            "outputs": self.outputs,
            "notes": self.notes,
            "withdrawn": self.withdrawn,
        }


class Registry:
    """A loaded registry/index.json. Read-only; load a new one to see a new publish."""

    def __init__(self, index: dict[str, Any]):
        if index.get("index_version") != INDEX_VERSION:
            raise RegistryError(
                "unsupported_index",
                f"registry index_version {index.get('index_version')!r} is not "
                f"{INDEX_VERSION}; update src/tools/registry.py to read it",
            )
        known_types = ir_types()
        self.generated_at: str = index.get("generated_at", "")
        self._modules: dict[str, dict[str, ModuleVersion]] = {}
        self._latest: dict[str, str] = {}
        self._withdrawn: set[str] = set()
        for name, entry in index.get("modules", {}).items():
            versions = {}
            for version, v in entry.get("versions", {}).items():
                if not SEMVER.match(version):
                    raise RegistryError("bad_index", f"{name}: version {version!r} is not semver")
                unknown = set(v["ir_types"]) - known_types
                if unknown:
                    raise RegistryError(
                        "bad_index", f"{name} {version}: unknown IR types {unknown}"
                    )
                versions[version] = ModuleVersion(
                    name=name,
                    version=version,
                    source=v["source"],
                    sha256=v["sha256"],
                    ir_types=tuple(v["ir_types"]),
                    terraform=v["terraform"],
                    description=v.get("description", ""),
                    secure_defaults=tuple(v.get("secure_defaults", [])),
                    inputs=v["inputs"],
                    outputs=v.get("outputs", {}),
                    notes=v.get("notes", ""),
                    withdrawn=bool(entry.get("withdrawn")),
                )
            if not versions:
                raise RegistryError("bad_index", f"{name} has no versions")
            latest = entry.get("latest") or max(versions, key=_semver)
            if latest not in versions:
                raise RegistryError("bad_index", f"{name}: latest {latest} is not a listed version")
            self._modules[name] = versions
            self._latest[name] = latest
            if entry.get("withdrawn"):
                self._withdrawn.add(name)
        self._by_source = {mv.source: mv for vs in self._modules.values() for mv in vs.values()}

    # ---- loading -------------------------------------------------------------------------------

    @classmethod
    def from_file(cls, path: str | Path) -> Registry:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_s3(
        cls, bucket: str, *, key: str = INDEX_KEY, s3: Any = None, region: str = "us-east-1"
    ) -> Registry:
        if s3 is None:
            import boto3

            s3 = boto3.client("s3", region_name=region)
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        return cls(json.loads(body))

    # ---- questions -----------------------------------------------------------------------------

    def modules(self) -> list[str]:
        """Names of the modules offered for new work (withdrawn ones are left out)."""
        return sorted(n for n in self._modules if n not in self._withdrawn)

    def versions(self, name: str) -> list[str]:
        self._known(name)
        return sorted(self._modules[name], key=_semver)

    def get(self, name: str, version: str | None = None) -> ModuleVersion:
        """A module version. Without `version`, the latest, which must not be withdrawn.

        An explicit version of a withdrawn module is still returned (with withdrawn=True), so
        Terraform generated earlier can still be checked and repaired.
        """
        self._known(name)
        if version is None:
            if name in self._withdrawn:
                raise RegistryError(
                    "module_withdrawn",
                    f"{name} is withdrawn and not offered for new work; "
                    f"available modules: {', '.join(self.modules())}",
                )
            version = self._latest[name]
        try:
            return self._modules[name][version]
        except KeyError:
            raise RegistryError(
                "unknown_version",
                f"{name} has no version {version}; published: {', '.join(self.versions(name))}",
            ) from None

    def for_ir_type(self, ir_type: str) -> list[ModuleVersion]:
        """Latest versions of the modules that can build an IR resource type."""
        if ir_type not in ir_types():
            raise RegistryError("unknown_ir_type", f"{ir_type!r} is not an IR resource type")
        return [self.get(n) for n in self.modules() if ir_type in self.get(n).ir_types]

    def find_source(self, source: str) -> ModuleVersion | None:
        """The module version a `source` string belongs to, or None if it isn't approved.

        An exact string match: the registry gate uses this, so near-misses (another bucket,
        another version, a `?ref=`) must not count.
        """
        return self._by_source.get(source)

    def _known(self, name: str) -> None:
        if name not in self._modules:
            raise RegistryError(
                "unknown_module",
                f"no module named {name!r}; available modules: {', '.join(self.modules())}",
            )


# ---- the agent tool ----------------------------------------------------------------------------

REGISTRY_LOOKUP_SPEC = {
    "name": "registry_lookup",
    "description": (
        "Look up approved Terraform modules in the registry. Give `ir_type` to list the modules "
        "that can build an IR resource type, or `module` (and optionally `version`) to get that "
        "module's exact source, input schema, outputs and secure defaults. Always use this, "
        "not search results, for input names and allowed values."
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "module": {"type": "string", "description": "Module name, e.g. data-rds"},
            "version": {"type": "string", "description": "Exact version; default latest"},
            "ir_type": {"type": "string", "description": "IR resource type, e.g. rds_instance"},
        },
    },
}


def registry_lookup(
    registry: Registry,
    *,
    module: str | None = None,
    version: str | None = None,
    ir_type: str | None = None,
) -> dict[str, Any]:
    """The `registry_lookup` tool. Always returns JSON-ready data; problems come back as
    {"error": code, "message": ...} so the agent can correct its call."""
    try:
        if bool(module) == bool(ir_type):
            raise RegistryError("bad_request", "give exactly one of `module` or `ir_type`")
        if ir_type:
            if version:
                raise RegistryError("bad_request", "`version` goes with `module`, not `ir_type`")
            candidates = registry.for_ir_type(ir_type)
            return {
                "ir_type": ir_type,
                "modules": [m.summary() for m in candidates],
                "note": (
                    "Call registry_lookup with `module` for the exact inputs."
                    if candidates
                    else "No approved module builds this IR type."
                ),
            }
        mv = registry.get(module, version)
        return {**mv.details(), "available_versions": registry.versions(mv.name)}
    except RegistryError as e:
        return {"error": e.code, "message": str(e)}
