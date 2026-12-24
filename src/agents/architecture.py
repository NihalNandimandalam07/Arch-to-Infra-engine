"""Agent 1, Architecture Analysis (DESIGN.md §8.2).

Reads ir/reviewed.json and writes analysis/architecture.json: the detected pattern, the tiers and
which resources belong to each, the request/data flows, the trust boundaries, and the
assumptions and concerns worth carrying forward. No tools: pure reasoning over the IR.

The answer is checked in code before it is accepted:
- every resource and link id it mentions exists in the IR;
- every resource is placed in at least one tier (nothing is overlooked);
- flows go through at least two resources.

    run = run_architecture(store)          # store: the job's ArtifactStore
    run.output                             # also written to analysis/architecture.json
"""

from __future__ import annotations

from typing import Any

from agents.artifacts import ArtifactStore
from agents.base import AgentError, AgentRun, record_run, run_agent
from agents.settings import AgentSettings
from agents.tools import SubmitTool, data_block
from ir.validate import IRValidationError, check_ir

INPUT_KEY = "ir/reviewed.json"
OUTPUT_KEY = "analysis/architecture.json"

PATTERNS = [
    "three_tier_web", "two_tier_web", "web_api", "static_site", "worker_queue", "batch",
    "data_pipeline", "other",
]  # fmt: skip
TIER_ROLES = [
    "external", "edge", "web", "app", "data", "storage", "network", "security", "observability",
    "management",
]  # fmt: skip
FLOW_KINDS = ["request", "data", "management", "logging", "replication"]

_ids = {"type": "array", "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,62}$"}}
_text = {"type": "string", "minLength": 1, "maxLength": 600}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["pattern", "summary", "tiers", "flows", "trust_boundaries", "assumptions",
                 "concerns"],  # fmt: skip
    "properties": {
        "pattern": {"enum": PATTERNS, "description": "The closest known pattern."},
        "pattern_detail": {**_text, "description": "Needed when pattern is 'other'."},
        "summary": {**_text, "maxLength": 1500,
                    "description": "What the system does and how, in a few sentences."},
        "tiers": {
            "type": "array", "minItems": 1, "maxItems": 20,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["name", "role", "resource_ids"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 60},
                    "role": {"enum": TIER_ROLES},
                    "resource_ids": {**_ids, "minItems": 1},
                    "notes": _text,
                },
            },
        },
        "flows": {
            "type": "array", "maxItems": 40,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["name", "kind", "path", "description"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 80},
                    "kind": {"enum": FLOW_KINDS},
                    "path": {**_ids, "minItems": 2,
                             "description": "Resource ids in the order traffic passes them."},
                    "link_ids": {**_ids, "description": "IR links this flow follows."},
                    "protocol": {"type": "string", "maxLength": 20},
                    "port": {"type": "integer", "minimum": 0, "maximum": 65535},
                    "description": _text,
                },
            },
        },
        "trust_boundaries": {
            "type": "array", "maxItems": 20,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["name", "description", "inside"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 80},
                    "description": _text,
                    "inside": {**_ids, "minItems": 1,
                               "description": "Resources inside this boundary."},
                    "crossing_link_ids": {**_ids,
                                          "description": "Links that cross into the boundary."},
                },
            },
        },
        "assumptions": {
            "type": "array", "maxItems": 30,
            "items": {"type": "object", "additionalProperties": False, "required": ["text"],
                      "properties": {"text": _text, "about": _ids}},
        },
        "concerns": {
            "type": "array", "maxItems": 30,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["severity", "text"],
                "properties": {"severity": {"enum": ["info", "warning"]}, "text": _text,
                               "about": _ids},
            },
        },
    },
}  # fmt: skip

SYSTEM_PROMPT = """\
You are the Architecture Analysis agent of an engine that turns AWS architecture diagrams into
Terraform. You receive the reviewed Architecture IR: the resources, links and groups an engineer
has confirmed. You describe the architecture so the next agents can add what the diagram left
out (security groups, IAM roles, encryption keys, logging) and check it against standards.

Describe only what the IR shows or clearly implies. Do not design new components and do not
judge compliance; another agent does that. When you rely on something the IR doesn't say
(e.g. which component serves users), record it as an assumption. Note anything that looks risky
or inconsistent as a concern.

Your analysis:
- pattern: the closest known pattern (pattern_detail if 'other').
- tiers: every resource in the IR must appear in at least one tier. Use role 'network' for the
  VPC, subnets and gateways, and 'external' for actors outside AWS such as internet users.
- flows: how requests and data move, as resource-id paths in order, with the IR link ids they
  follow and the protocol and port when the IR gives them.
- trust_boundaries: where the trust level changes (e.g. internet to the public subnets, public to
  private, application to data), with the links that cross each boundary.

Use only ids that exist in the IR. Call submit_analysis once with the complete analysis. If it
is rejected, fix every problem listed and submit again."""


def _check(ir: dict[str, Any]) -> Any:
    resources = {r["id"] for r in ir["resources"]}
    links = {link["id"] for link in ir["links"]}

    def check(answer: dict[str, Any]) -> list[str]:
        problems = []

        def known(ids: list[str], where: str, valid: set[str], kind: str) -> None:
            for i in ids:
                if i not in valid:
                    problems.append(f"{where}: {i!r} is not a {kind} id in the IR")

        placed: set[str] = set()
        for n, tier in enumerate(answer["tiers"]):
            known(tier["resource_ids"], f"tiers/{n}", resources, "resource")
            placed.update(tier["resource_ids"])
        for n, flow in enumerate(answer["flows"]):
            known(flow["path"], f"flows/{n}/path", resources, "resource")
            known(flow.get("link_ids", []), f"flows/{n}/link_ids", links, "link")
        for n, b in enumerate(answer["trust_boundaries"]):
            known(b["inside"], f"trust_boundaries/{n}/inside", resources, "resource")
            known(b.get("crossing_link_ids", []), f"trust_boundaries/{n}/crossing_link_ids",
                  links, "link")  # fmt: skip
        for field in ("assumptions", "concerns"):
            for n, item in enumerate(answer[field]):
                known(item.get("about", []), f"{field}/{n}/about", resources | links, "resource")
        missing = sorted(resources - placed)
        if missing:
            problems.append(f"tiers: these resources are in no tier: {', '.join(missing)}")
        if answer["pattern"] == "other" and not answer.get("pattern_detail"):
            problems.append("pattern_detail: describe the pattern when it is 'other'")
        return problems

    return check


def load_reviewed(store: ArtifactStore) -> dict[str, Any]:
    ir = store.read_json(INPUT_KEY)
    if ir.get("stage") != "reviewed":
        raise ValueError(f"{INPUT_KEY} is at stage {ir.get('stage')!r}, not 'reviewed'")
    try:
        check_ir(ir)
    except IRValidationError as e:
        raise ValueError(f"{INPUT_KEY} is not valid: {e}") from None
    return ir


def prompt_for(ir: dict[str, Any]) -> str:
    return (
        "Analyse this reviewed architecture. The deployment parameters are part of the IR.\n\n"
        + data_block("reviewed_ir", ir)
    )


def run_architecture(
    store: ArtifactStore,
    *,
    settings: AgentSettings | None = None,
    model: Any = None,
    overwrite: bool = False,
) -> AgentRun:
    """Run the agent on the job's reviewed IR; writes analysis/architecture.json and the run
    record. Raises AgentError (after recording the run) if no answer was accepted."""
    ir = load_reviewed(store)
    try:
        run = run_agent(
            settings=settings or AgentSettings.for_agent("architecture"),
            system_prompt=SYSTEM_PROMPT,
            prompt=prompt_for(ir),
            submit=SubmitTool(
                "submit_analysis",
                "Submit the complete architecture analysis (once).",
                SCHEMA,
                check=_check(ir),
            ),
            model=model,
        )
    except AgentError as e:
        record_run(store, e.run)
        raise
    store.write_json(OUTPUT_KEY, run.output, overwrite=overwrite)
    record_run(store, run)
    return run
