"""The OPA policy library (policies/, DESIGN.md §8.2, §11), as agents and the validator use it.

Each policy is one Rego file, policies/<id>.rego, in package a2i.policies.<id>, with a METADATA
header: title, description and custom fields (id, severity, ir_types, terraform_types,
satisfied_by, remediation). The same files are read by the Standards agent (list_policies,
read_policy) and run against the Terraform plan by the validator (evaluate).

    library = PolicyLibrary.load()            # parses the headers; no OPA needed
    library.list_policies()                   # the agent tool: id, title, severity, types
    library.read_policy("RDS-001")            # the agent tool: metadata and the Rego source
    evaluate(plan_json)                       # runs every policy with `opa eval`
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

POLICIES_DIR = Path(__file__).resolve().parents[2] / "policies"
SEVERITIES = ("low", "medium", "high", "critical")
SATISFIED_BY = ("module", "design")
POLICY_ID = re.compile(r"^[A-Z][A-Z0-9]{1,4}-[0-9]{3}$")  # S3-001, EC2-001, RDS-001
_METADATA = re.compile(r"\A# METADATA\n((?:#.*\n)+?)package (\S+)", re.M)


class PolicyError(ValueError):
    """A policy file without a valid header, an unknown policy id, or OPA failing."""


@dataclass(frozen=True)
class Policy:
    id: str
    title: str
    description: str
    severity: str
    ir_types: tuple[str, ...]
    applies_to_all: bool
    terraform_types: tuple[str, ...]
    satisfied_by: str
    remediation: str
    package: str
    path: Path
    sha256: str

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "severity": self.severity,
            "ir_types": list(self.ir_types),
            "applies_to_all": self.applies_to_all,
            "satisfied_by": self.satisfied_by,
        }

    def details(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "description": self.description,
            "terraform_types": list(self.terraform_types),
            "remediation": self.remediation,
            "rego": self.path.read_text(encoding="utf-8"),
        }


def _parse(path: Path) -> Policy:
    text = path.read_text(encoding="utf-8")
    m = _METADATA.match(text)
    if not m:
        raise PolicyError(f"{path.name}: no '# METADATA' header before the package line")
    header = yaml.safe_load("\n".join(line[2:] for line in m.group(1).splitlines()))
    custom = header.get("custom") or {}
    pid = custom.get("id", "")
    problems = []
    if not POLICY_ID.match(str(pid)):
        problems.append(f"id {pid!r} is not like RDS-001")
    if custom.get("severity") not in SEVERITIES:
        problems.append(f"severity must be one of {SEVERITIES}")
    if custom.get("satisfied_by") not in SATISFIED_BY:
        problems.append(f"satisfied_by must be one of {SATISFIED_BY}")
    for field in ("title", "description"):
        if not header.get(field):
            problems.append(f"{field} is missing")
    if not custom.get("remediation"):
        problems.append("remediation is missing")
    expected_package = "a2i.policies." + str(pid).lower().replace("-", "_")
    if m.group(2) != expected_package:
        problems.append(f"package must be {expected_package}")
    if problems:
        raise PolicyError(f"{path.name}: " + "; ".join(problems))
    return Policy(
        id=pid,
        title=header["title"].strip(),
        description=" ".join(header["description"].split()),
        severity=custom["severity"],
        ir_types=tuple(custom.get("ir_types") or ()),
        applies_to_all=bool(custom.get("applies_to_all")),
        terraform_types=tuple(custom.get("terraform_types") or ()),
        satisfied_by=custom["satisfied_by"],
        remediation=" ".join(custom["remediation"].split()),
        package=m.group(2),
        path=path,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


class PolicyLibrary:
    """Every policy in a directory (default policies/), by id."""

    def __init__(self, policies: list[Policy], directory: Path):
        self.directory = directory
        self._by_id: dict[str, Policy] = {}
        for p in sorted(policies, key=lambda p: p.id):
            if p.id in self._by_id:
                raise PolicyError(f"{p.id} is defined twice")
            self._by_id[p.id] = p

    @classmethod
    def load(cls, directory: str | Path = POLICIES_DIR) -> PolicyLibrary:
        path = Path(directory)
        files = sorted(f for f in path.glob("*.rego") if f.name != "main.rego")
        if not files:
            raise PolicyError(f"no policies in {path}")
        return cls([_parse(f) for f in files], path)

    def __iter__(self):
        return iter(self._by_id.values())

    def __len__(self) -> int:
        return len(self._by_id)

    def get(self, policy_id: str) -> Policy:
        try:
            return self._by_id[policy_id]
        except KeyError:
            raise PolicyError(
                f"no policy {policy_id!r}; policies: {', '.join(self._by_id)}"
            ) from None

    def applies_to(self, policy: Policy, ir_type: str) -> bool:
        return policy.applies_to_all or ir_type in policy.ir_types

    def versions(self) -> dict[str, str]:
        """SHA-256 of each policy file, for the evidence record."""
        return {p.id: p.sha256 for p in self}

    # ---- the agent tools ------------------------------------------------------------------------

    def list_policies(self) -> dict[str, Any]:
        return {"policies": [p.summary() for p in self]}

    def read_policy(self, policy_id: str) -> dict[str, Any]:
        return self.get(policy_id).details()


LIST_POLICIES_SPEC = {
    "name": "list_policies",
    "description": (
        "List the security policies every generated deployment must meet: id, title, severity, "
        "the IR resource types each applies to, and whether an approved module satisfies it by "
        "default (satisfied_by 'module') or it depends on the architecture ('design')."
    ),
    "input_schema": {"type": "object", "properties": {}},
}

READ_POLICY_SPEC = {
    "name": "read_policy",
    "description": (
        "Read one policy in full: its description, remediation, the Terraform resource types "
        "it checks, and its Rego source (the exact rule run against the Terraform plan)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"policy_id": {"type": "string", "description": "e.g. RDS-001"}},
        "required": ["policy_id"],
    },
}


# ---- running the policies ----------------------------------------------------------------------


def evaluate(
    plan: dict[str, Any],
    *,
    directory: str | Path = POLICIES_DIR,
    opa: str = "opa",
    timeout: int = 120,
) -> dict[str, Any]:
    """Run every policy on a plan (`terraform show -json`): {passed, violations, warnings}."""
    binary = shutil.which(opa)
    if binary is None:
        raise PolicyError("opa is not installed (https://www.openpolicyagent.org/docs)")
    done = subprocess.run(  # noqa: S603 - fixed arguments, plan on stdin
        [
            binary,
            "eval",
            "--format",
            "json",
            "--stdin-input",
            "--data",
            str(directory),
            "data.a2i.main",
        ],  # fmt: skip
        input=json.dumps(plan),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if done.returncode != 0:
        raise PolicyError(f"opa eval failed: {done.stderr.strip() or done.stdout.strip()}")
    try:
        result = json.loads(done.stdout)["result"][0]["expressions"][0]["value"]
    except (KeyError, IndexError, json.JSONDecodeError):
        raise PolicyError(f"unexpected opa output: {done.stdout[:300]}") from None
    return {
        "passed": result["passed"],
        "violations": result["violations"],
        "warnings": result["warnings"],
    }
