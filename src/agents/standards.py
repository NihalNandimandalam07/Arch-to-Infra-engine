"""Agent 3, Standards & Risk (DESIGN.md §8.2).

Reads ir/enriched.json and analysis/dependencies.json and checks the design against the policy
library (policies/). Writes analysis/standards.json: one finding per policy and resource, and a
risk register. It reports; it never changes the architecture or the module inputs (the approved
modules enforce the secure defaults, and the validator runs the same policies on the plan).

Each finding has a status:
- pass             the design meets the policy as drawn;
- auto_remediated  the IR doesn't say, and the approved module's secure default makes it comply;
- risk             complying would change the architecture (e.g. a database drawn in a public
                   subnet); it goes in the risk register for the approver, never fixed silently;
- not_applicable   the policy doesn't apply to this resource in this deployment.

The answer is checked in code before it is accepted:
- every policy and resource id exists, and a policy is only applied to resource types it covers;
- coverage: every (policy, resource) pair the policy applies to has exactly one finding;
- every `risk` finding has a matching risk-register entry, and every entry a `risk` finding;
- facts the code can decide are not left to the model: a database or server drawn in a public
  subnet must be reported as a risk.

    run = run_standards(store, registry=registry)
"""

from __future__ import annotations

from typing import Any

from agents.artifacts import ArtifactStore
from agents.base import AgentError, AgentRun, record_run, run_agent
from agents.requirements import DEPENDENCIES_KEY, ENRICHED_KEY
from agents.settings import AgentSettings
from agents.tools import SubmitTool, ToolFailure, data_block, make_tool
from ir.validate import IRValidationError, check_ir
from tools.policies import (
    LIST_POLICIES_SPEC,
    READ_POLICY_SPEC,
    PolicyError,
    PolicyLibrary,
)
from tools.registry import REGISTRY_LOOKUP_SPEC, Registry, registry_lookup

OUTPUT_KEY = "analysis/standards.json"
STATUSES = ["pass", "auto_remediated", "risk", "not_applicable"]
NOT_AWS = {"external_actor", "unknown"}  # not deployed, so no policy applies

_ids = {"type": "array", "minItems": 1,
        "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,62}$"}}  # fmt: skip
_text = {"type": "string", "minLength": 1, "maxLength": 800}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "risks", "summary"],
    "properties": {
        "findings": {
            "type": "array", "minItems": 1, "maxItems": 300,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["policy_id", "resource_ids", "status", "evidence"],
                "properties": {
                    "policy_id": {"type": "string"},
                    "resource_ids": _ids,
                    "status": {"enum": STATUSES},
                    "evidence": {**_text, "description":
                                 "Why: the IR fact or the module secure default it rests on."},
                },
            },
        },
        "risks": {
            "type": "array", "maxItems": 50,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["id", "policy_id", "severity", "resource_ids", "description",
                             "recommendation"],
                "properties": {
                    "id": {"type": "string", "pattern": "^risk_[a-z0-9_]{1,60}$"},
                    "policy_id": {"type": "string"},
                    "severity": {"enum": ["low", "medium", "high", "critical"]},
                    "resource_ids": _ids,
                    "description": _text,
                    "recommendation": _text,
                },
            },
        },
        "summary": {**_text, "maxLength": 1500},
    },
}  # fmt: skip

SYSTEM_PROMPT = """\
You are the Standards & Risk agent of an engine that turns AWS architecture diagrams into
Terraform built only from approved modules. You receive the enriched Architecture IR and the
dependency analysis (which approved module builds each resource). You check the design against
the organisation's security policies and report; you never change the architecture.

For every policy (list_policies), and every IR resource the policy applies to (its ir_types, or
every deployed resource when applies_to_all is true; external actors are not deployed), give
exactly one finding. Several resources with the same status and reason can share a finding.
Statuses:
- pass: the design meets the policy as drawn (e.g. the database sits in a private data subnet).
- auto_remediated: the IR doesn't specify it, and the approved module's secure default makes the
  resource comply (e.g. encryption, IMDSv2, flow logs). Name the module and the default.
- risk: complying would change the architecture the engineer approved (e.g. a database or server
  drawn in a public subnet, a prod data tier in one zone). Never treat these as fixed. Add a
  risk-register entry for each, with a severity and a recommendation for the approver.
- not_applicable: the policy doesn't apply to this resource in this deployment (e.g. a prod-only
  rule in dev). Say why.

Use read_policy for a policy's exact rule and remediation, and registry_lookup (module name from
the dependency analysis) for a module's secure defaults, before you rely on them. Evidence must
cite the IR fact or the module default it rests on; keep it short and factual.

Call submit_standards once with every finding, the risk register (empty if there are no risks)
and a short summary for the approver. If it is rejected, fix every problem and submit again."""


def _public_subnets(ir: dict[str, Any]) -> set[str]:
    return {
        r["id"]
        for r in ir["resources"]
        if r["type"] == "subnet" and r["properties"].get("tier") == "public"
    }


def required_risks(ir: dict[str, Any]) -> dict[tuple[str, str], str]:
    """(policy, resource) pairs the code knows must be risks, with the reason."""
    public = _public_subnets(ir)
    out = {}
    for r in ir["resources"]:
        if r.get("parent") not in public:
            continue
        if r["type"] == "rds_instance":
            out[("RDS-001", r["id"])] = f"{r['id']} is drawn in public subnet {r['parent']}"
        elif r["type"] in ("ec2_instance", "autoscaling_group"):
            out[("EC2-002", r["id"])] = f"{r['id']} is drawn in public subnet {r['parent']}"
    return out


def _check(ir: dict[str, Any], library: PolicyLibrary) -> Any:
    types = {r["id"]: r["type"] for r in ir["resources"]}
    policies = {p.id: p for p in library}

    def applies(pid: str, rid: str) -> bool:
        return types[rid] not in NOT_AWS and library.applies_to(policies[pid], types[rid])

    expected = {(pid, rid) for pid in policies for rid in types if applies(pid, rid)}
    must_be_risk = required_risks(ir)

    def check(answer: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        status: dict[tuple[str, str], str] = {}
        for n, f in enumerate(answer["findings"]):
            pid = f["policy_id"]
            if pid not in policies:
                problems.append(f"findings/{n}: no policy {pid!r} (see list_policies)")
                continue
            for rid in f["resource_ids"]:
                if rid not in types:
                    problems.append(f"findings/{n}: {rid!r} is not a resource id in the IR")
                elif not applies(pid, rid):
                    problems.append(f"findings/{n}: {pid} doesn't apply to {rid} ({types[rid]})")
                elif (pid, rid) in status:
                    problems.append(f"findings/{n}: {pid} / {rid} has more than one finding")
                else:
                    status[(pid, rid)] = f["status"]
        missing = sorted(expected - set(status))
        if missing:
            shown = ", ".join(f"{p}/{r}" for p, r in missing[:40])
            more = f" and {len(missing) - 40} more" if len(missing) > 40 else ""
            problems.append(f"no finding for: {shown}{more}")

        registered: set[tuple[str, str]] = set()
        for n, risk in enumerate(answer["risks"]):
            if risk["policy_id"] not in policies:
                problems.append(f"risks/{n}: no policy {risk['policy_id']!r}")
                continue
            for rid in risk["resource_ids"]:
                key = (risk["policy_id"], rid)
                registered.add(key)
                if status.get(key) not in (None, "risk"):
                    problems.append(f"risks/{n}: {key[0]} / {rid} is in the risk register but its "
                                    f"finding says {status[key]!r}")  # fmt: skip
        for key, s in sorted(status.items()):
            if s == "risk" and key not in registered:
                problems.append(f"{key[0]} / {key[1]} is a risk but has no risk-register entry")
        for key, reason in sorted(must_be_risk.items()):
            if key in status and status[key] != "risk":
                problems.append(f"{key[0]} / {key[1]} must be a risk: {reason}; the module would "
                                "move it, which changes the approved architecture")  # fmt: skip
        ids = [r["id"] for r in answer["risks"]]
        if len(ids) != len(set(ids)):
            problems.append("risks: ids must be unique")
        return problems

    return check


def load_enriched(store: ArtifactStore) -> dict[str, Any]:
    ir = store.read_json(ENRICHED_KEY)
    if ir.get("stage") != "enriched":
        raise ValueError(f"{ENRICHED_KEY} is at stage {ir.get('stage')!r}, not 'enriched'")
    try:
        check_ir(ir)
    except IRValidationError as e:
        raise ValueError(f"{ENRICHED_KEY} is not valid: {e}") from None
    return ir


REPAIR_NOTE = """

This is a re-check after a failed attempt. <repair_feedback> lists what the checks of the
previous Terraform found (policy violations from the real plan among them). The enriched IR may
have changed since. A policy the plan violated must not be reported as pass or auto_remediated
unless the IR change fixes it; if it isn't fixed, report it as a risk."""


def prompt_for(
    ir: dict[str, Any], dependencies: dict[str, Any], feedback: list[str] | None = None
) -> str:
    deps = {k: dependencies[k] for k in ("resource_modules", "decisions") if k in dependencies}
    text = (
        "Check this design against the security policies.\n\n"
        + data_block("enriched_ir", ir)
        + "\n\n"
        + data_block("dependencies", deps)
    )
    if feedback:
        text += REPAIR_NOTE + "\n\n" + data_block("repair_feedback", {"errors": feedback})
    return text


def run_standards(
    store: ArtifactStore,
    *,
    registry: Registry,
    library: PolicyLibrary | None = None,
    settings: AgentSettings | None = None,
    model: Any = None,
    overwrite: bool = False,
    feedback: list[str] | None = None,
) -> AgentRun:
    """Run the agent; writes analysis/standards.json (with the policy versions used) and the
    run record. feedback: errors from a failed attempt (a re-check in repair mode).
    Raises AgentError (after recording the run) if no answer was accepted."""
    ir = load_enriched(store)
    dependencies = store.read_json(DEPENDENCIES_KEY)
    library = library or PolicyLibrary.load()

    def read_policy(policy_id: str) -> dict[str, Any]:
        try:
            return library.read_policy(policy_id)
        except PolicyError as e:
            raise ToolFailure(str(e)) from None

    tools = [
        make_tool(LIST_POLICIES_SPEC["name"], LIST_POLICIES_SPEC["description"],
                  LIST_POLICIES_SPEC["input_schema"], library.list_policies),
        make_tool(READ_POLICY_SPEC["name"], READ_POLICY_SPEC["description"],
                  READ_POLICY_SPEC["input_schema"], read_policy),
        make_tool("registry_lookup", REGISTRY_LOOKUP_SPEC["description"],
                  REGISTRY_LOOKUP_SPEC["input_schema"],
                  lambda **kw: registry_lookup(registry, **kw)),
    ]  # fmt: skip
    try:
        run = run_agent(
            settings=settings or AgentSettings.for_agent("standards"),
            system_prompt=SYSTEM_PROMPT,
            prompt=prompt_for(ir, dependencies, feedback),
            submit=SubmitTool(
                "submit_standards",
                "Submit every finding, the risk register and a summary (once).",
                SCHEMA,
                check=_check(ir, library),
            ),
            tools=tools,
            model=model,
        )
    except AgentError as e:
        record_run(store, e.run)
        raise
    store.write_json(
        OUTPUT_KEY, {**run.output, "policy_versions": library.versions()}, overwrite=overwrite
    )
    record_run(store, run)
    return run
