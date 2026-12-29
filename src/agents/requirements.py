"""Agent 2, Requirements & Dependency (DESIGN.md §8.2).

Reads ir/reviewed.json and analysis/architecture.json. Adds what the diagram leaves out but the
architecture needs: security groups (from the links), IAM roles, KMS keys, the logs bucket, log
groups, alarms, and per-AZ subnets or NAT gateways. Each addition is an `inferred` resource with
a rationale. Writes ir/enriched.json and analysis/dependencies.json.

The model only *proposes* additions; code decides whether they are good enough:
- the additions are merged into the reviewed IR (nothing already there can be changed or
  removed, and only supporting resource types may be added, never servers, databases or load
  balancers);
- the result must pass the IR validator at stage `enriched`;
- the six generation tools and Assembly are run on it as a dry run: any blocking problem (e.g.
  "no KMS key encrypts the database") rejects the proposal.

The agent can try proposals with `check_enrichment` as often as its tool budget allows before it
submits. analysis/dependencies.json comes from the accepted dry run: which module builds each
resource, which module calls use which, and the build order.

    run = run_requirements(store, registry=registry, context=GenerationContext(account_id))
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from agents.architecture import OUTPUT_KEY as ARCHITECTURE_KEY
from agents.architecture import load_reviewed
from agents.artifacts import ArtifactStore
from agents.base import AgentError, AgentRun, record_run, run_agent
from agents.settings import AgentSettings
from agents.tools import SubmitTool, data_block, make_tool
from ir import load_schema
from ir.validate import IRValidationError, check_ir
from tools.assembly import AssemblyError, assemble
from tools.generation import GenerationContext, GenerationError, run_all
from tools.kb_search import KB_SEARCH_SPEC, kb_search
from tools.registry import REGISTRY_LOOKUP_SPEC, Registry, registry_lookup

ENRICHED_KEY = "ir/enriched.json"
DEPENDENCIES_KEY = "analysis/dependencies.json"

# What the agent may add. Never servers, databases or load balancers: that would change the
# architecture the engineer approved.
INFERABLE_TYPES = [
    "subnet", "internet_gateway", "nat_gateway", "security_group", "iam_role", "kms_key",
    "s3_bucket", "cloudwatch_log_group", "cloudwatch_alarm",
]  # fmt: skip
# Regional resources: related by attached_to/encrypts/source/target, never contained in another
# resource. Only a region group may be their parent.
NOT_CONTAINED = {"iam_role", "kms_key", "s3_bucket", "cloudwatch_log_group", "cloudwatch_alarm"}


@cache
def answer_schema() -> dict[str, Any]:
    """The submit/check tools' input: inferred resources, advisory questions and notes."""
    defs = copy.deepcopy(load_schema()["$defs"])
    for name in ("source", "deployment", "review", "group", "link", "evidence"):
        defs.pop(name)
    resource = defs["resource"]
    resource["properties"]["origin"] = {"const": "inferred"}
    resource["properties"]["type"] = {"enum": INFERABLE_TYPES}
    resource["properties"].pop("evidence")
    resource["required"] = [*resource["required"], "rationale"]
    resource["properties"]["rationale"] = {
        "type": "string", "minLength": 10, "maxLength": 1000,
        "description": "Why this resource is needed, citing the IR ids/links it comes from.",
    }  # fmt: skip
    question = defs["question"]
    question["properties"]["severity"] = {"const": "advisory"}
    for name in ("answer", "answered_by"):
        question["properties"].pop(name)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["resources", "notes"],
        "properties": {
            "resources": {"type": "array", "maxItems": 80, "items": {"$ref": "#/$defs/resource"}},
            "questions": {"type": "array", "maxItems": 10, "items": {"$ref": "#/$defs/question"}},
            "notes": {
                "type": "array", "maxItems": 20,
                "items": {"type": "string", "minLength": 1, "maxLength": 500},
                "description": "Decisions and assumptions a reviewer should know about.",
            },
        },
        "$defs": defs,
    }  # fmt: skip


# ---- deciding whether a proposal is good enough ------------------------------------------------


@dataclass
class Assessment:
    """The dry run of one proposal."""

    problems: list[str] = field(default_factory=list)  # any problem rejects the proposal
    warnings: list[str] = field(default_factory=list)  # shown, not blocking
    # Facts missing from the reviewed IR that only an engineer can supply (a CIDR, a zone, the
    # database engine...). They don't reject the proposal: no addition can fix them, so the job
    # stops for the engineer instead of retrying.
    blocked_by_engineer: list[str] = field(default_factory=list)
    enriched: dict[str, Any] | None = None
    dependencies: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return not self.problems

    def for_model(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "problems": self.problems, "warnings": self.warnings}
        if self.blocked_by_engineer:
            out["needs_engineer"] = self.blocked_by_engineer
            out["note"] = (
                "needs_engineer lists facts missing from the reviewed IR; no addition "
                "can fix them. Submit these additions; the job stops for the engineer."
            )
        elif self.dependencies:
            out["module_calls"] = len(self.dependencies["module_calls"])
        return out


def enrich(reviewed: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """The reviewed IR plus the proposed resources and questions, at stage `enriched`."""
    enriched = copy.deepcopy(reviewed)
    enriched["stage"] = "enriched"
    enriched["resources"] = [*enriched["resources"], *copy.deepcopy(answer["resources"])]
    enriched["questions"] = [*enriched["questions"], *copy.deepcopy(answer.get("questions", []))]
    return enriched


def _where(path: str, reviewed: dict[str, Any], enriched: dict[str, Any]) -> str:
    """An IR JSON pointer, in terms of the proposal: /resources/17/x -> resources[3] (id)/x."""
    m = re.match(r"^/(resources|questions)/(\d+)(.*)$", path)
    if not m:
        return path
    kind, index, rest = m.group(1), int(m.group(2)), m.group(3)
    offset = len(reviewed[kind])
    item = enriched[kind][index] if index < len(enriched[kind]) else {}
    if index < offset:
        return f"reviewed IR {kind} {item.get('id', index)!r}{rest}"
    return f"{kind}[{index - offset}] ({item.get('id', '?')}){rest}"


def assess(
    reviewed: dict[str, Any],
    answer: dict[str, Any],
    *,
    registry: Registry,
    context: GenerationContext,
) -> Assessment:
    """Merge the proposal, validate it, and dry-run generation and Assembly on it."""
    result = Assessment()
    groups = {g["id"]: g for g in reviewed["groups"]}
    for n, r in enumerate(answer["resources"]):
        where = f"resources[{n}] ({r['id']})"
        if r["type"] == "s3_bucket" and r.get("properties", {}).get("purpose") != "logs":
            result.problems.append(
                f"{where}: only a logs bucket (purpose 'logs') may be inferred; "
                "other buckets must be drawn on the diagram"
            )
        parent = r.get("parent")
        contained = parent is not None and groups.get(parent, {}).get("kind") != "region"
        if r["type"] in NOT_CONTAINED and contained:
            result.problems.append(
                f"{where}/parent: a {r['type']} is not inside another resource; leave parent "
                "out (use attached_to, encrypts, source or target to relate it)"
            )
    enriched = enrich(reviewed, answer)
    result.problems.extend(_nat_problems(enriched, answer))
    try:
        issues = check_ir(enriched)
    except IRValidationError as e:
        issues = e.issues
    for i in issues:
        line = f"{_where(i.path, reviewed, enriched)}: [{i.code}] {i.message}"
        (result.problems if i.severity == "error" else result.warnings).append(line)
    if result.problems:
        return result

    try:
        results = run_all(enriched, registry=registry, context=context)
    except GenerationError as e:
        result.problems.append(f"generation: {e}")
        return result
    drawn = {r["id"] for r in reviewed["resources"]} | {lk["id"] for lk in reviewed["links"]}
    for tool, r in results.items():
        for p in r["problems"]:
            line = f"generate_{tool}: {p['resource']}: {p['message']}"
            if p["severity"] != "blocking":
                result.warnings.append(line)
            elif p.get("fix_by") == "engineer" and p["resource"] in drawn:
                result.blocked_by_engineer.append(line)
            else:
                result.problems.append(line)
    if result.problems:
        result.blocked_by_engineer = []  # fix the agent's own problems first
        return result
    if result.blocked_by_engineer:  # nothing to assemble: the engineer must complete the IR
        result.enriched = enriched
        result.dependencies = {
            "blocked_by_engineer": result.blocked_by_engineer, "build_order": [],
            "module_calls": [], "resource_modules": {}, "decisions": [],
            "warnings": result.warnings, "variables": [],
        }  # fmt: skip
        return result

    try:
        files = assemble(results, enriched, registry=registry, fmt=False)
    except AssemblyError as e:
        result.problems.extend(f"assembly: {p}" for p in e.problems)
        return result
    result.enriched = enriched
    result.dependencies = _dependencies(json.loads(files["generation.json"]))
    return result


def _nat_problems(enriched: dict[str, Any], answer: dict[str, Any]) -> list[str]:
    """Zones with private app subnets but no NAT gateway: refused in prod; in dev/test allowed
    only with an advisory question about it, so a person decides (not the model's say-so)."""
    by_id = {r["id"]: r for r in enriched["resources"]}

    def zone(subnet_id: str | None) -> str | None:
        subnet = by_id.get(subnet_id or "", {})
        return subnet.get("properties", {}).get("availability_zone")

    app_zones = {
        r["properties"].get("availability_zone")
        for r in enriched["resources"]
        if r["type"] == "subnet" and r["properties"].get("tier") == "private_app"
    } - {None}
    nats = [r for r in enriched["resources"] if r["type"] == "nat_gateway"]
    missing = sorted(app_zones - {zone(n.get("parent")) for n in nats})
    if not nats or not missing:
        return []  # no NAT at all is the generation tools' call; full coverage is fine
    if enriched["deployment"]["environment"] == "prod":
        return [
            f"prod needs a NAT gateway in each zone with private app subnets; none in "
            f"{', '.join(missing)} (add one in that zone's public subnet)"
        ]
    nat_ids = {n["id"] for n in nats}
    asked = any(nat_ids & set(q.get("related_ids", [])) for q in answer.get("questions", []))
    if asked:
        return []
    return [
        f"no NAT gateway in {', '.join(missing)}: either add one there, or keep the shared NAT "
        f"gateway and add an advisory question (related_ids: {', '.join(sorted(nat_ids))}) "
        "asking whether to add one per zone"
    ]


def _dependencies(evidence: dict[str, Any]) -> dict[str, Any]:
    """analysis/dependencies.json: the module per resource, the call graph and build order."""
    calls = [
        {
            k: m[k]
            for k in ("key", "tool", "module", "version", "ir_resource_ids", "uses_outputs_of")
        }
        for m in evidence["modules"]
    ]
    return {
        "build_order": [c["key"] for c in calls],
        "module_calls": calls,
        "resource_modules": {
            rid: {"call": c["key"], "module": c["module"], "version": c["version"]}
            for c in calls
            for rid in c["ir_resource_ids"]
        },
        "decisions": evidence["decisions"],
        "warnings": evidence["warnings"],
        "variables": evidence["variables"],
    }


# ---- the agent ---------------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are the Requirements & Dependency agent of an engine that turns AWS architecture diagrams
into Terraform built only from approved modules. You receive the reviewed Architecture IR (what
an engineer confirmed from the diagram) and an architecture analysis. Diagrams leave out the
supporting resources a secure deployment needs. You add them, as resources with origin
"inferred", each with a rationale that cites the IR ids and link ids it comes from.

You may only add these types: subnet, internet_gateway, nat_gateway, security_group, iam_role,
kms_key, s3_bucket (logs buckets only), cloudwatch_log_group, cloudwatch_alarm. You can't change
or remove anything already in the IR. If the architecture itself seems wrong, say so in `notes`
or an advisory question instead.

Your notes are read by the engineer who approves the Terraform, so keep them factual: never say
a reviewer agreed to or accepted something unless the IR's review or an answered question says
so. Mark your own judgements as such.

What a deployment from approved modules needs:
- Security groups: one per load balancer, server group (ASG or EC2) and database, attached with
  `attached_to` and parented to the VPC. Ingress comes from the IR links: traffic from internet
  users becomes `from_cidr: 0.0.0.0/0`; traffic from another component becomes `from_resource:
  <that component's security group>`. Use the link's port and protocol, and set
  `derived_from_link` to the link id. Never open other ports.
- IAM roles: one `assumed_by: ec2` role per server group, with `access` entries for the buckets
  its links reach (read, write or read_write). One `assumed_by: rds_monitoring` role per
  database (enhanced monitoring is required).
- KMS keys: customer-managed keys for everything stored. A data key `encrypts` the databases,
  the non-log buckets and the server groups (their disks). A logs key `encrypts` the log groups
  and the VPCs (their flow logs). Logs buckets use S3-managed encryption, so no key encrypts them.
- Logs bucket: one s3_bucket with purpose "logs" when there is a load balancer or another bucket
  (load balancer access logs and S3 server access logs go there).
- Log groups: one cloudwatch_log_group per server group (`source`), with a retention (90 days
  unless the IR says otherwise).
- Availability: the deployment's `availability_zones` says how many zones to use. Each subnet
  tier needs a subnet in each zone (non-overlapping CIDRs inside the VPC, in the deployment's
  region). NAT gateways: in prod, one per zone that has private app subnets, each in a public
  subnet of the same zone. In dev or test, one shared NAT gateway is acceptable to save cost;
  if you keep a single one, add an advisory question asking whether to add one per zone, so a
  person decides.
- Alarms: at least CPU for each server group, healthy hosts for servers behind a load balancer,
  5xx errors for each load balancer, and free storage for each database. Use metrics the
  obs-cloudwatch module knows (registry_lookup with module "obs-cloudwatch" lists them).

Work in this order:
1. Read the IR and the analysis. Use registry_lookup (and kb_search, if offered) when you need
   to know what a module requires or allows.
2. Draft the additions and call check_enrichment. It merges them into the IR, validates the
   result and dry-runs the Terraform generation tools. Fix every problem it reports and check
   again. Warnings don't block, but read them.
3. When check_enrichment returns ok, call submit_enrichment with exactly the same additions,
   plus notes on the decisions a reviewer should know (e.g. one NAT gateway per zone).

If check_enrichment returns ok with `needs_engineer`, the reviewed IR lacks facts only the
engineer can supply (a CIDR, a zone, the database engine, path routing, a link's port). Don't
try to work around them: submit your additions; the job then stops and the engineer completes
the IR.

`parent` means "contained in": subnets and security groups have the VPC as parent, NAT gateways
their public subnet. Roles, keys, buckets, log groups and alarms are regional: leave their parent
out and relate them with attached_to, encrypts, source or target.

Ids are lowercase snake_case and must not clash with ids already in the IR (e.g. sg_alb, sg_app,
role_app, kms_data, kms_logs, s3_logs, log_app, alarm_app_cpu)."""


def _tools(
    reviewed: dict[str, Any],
    *,
    registry: Registry,
    context: GenerationContext,
    kb: tuple[str, Any] | None,
) -> tuple[list[Any], SubmitTool, dict[str, Assessment]]:
    cache_: dict[str, Assessment] = {}

    def assessed(answer: dict[str, Any]) -> Assessment:
        key = json.dumps(answer, sort_keys=True)
        if key not in cache_:
            cache_[key] = assess(reviewed, answer, registry=registry, context=context)
        return cache_[key]

    def check_enrichment(**answer: Any) -> dict[str, Any]:
        return assessed(answer).for_model()

    schema = answer_schema()
    tools = [
        make_tool(
            "registry_lookup",
            REGISTRY_LOOKUP_SPEC["description"],
            REGISTRY_LOOKUP_SPEC["input_schema"],
            lambda **kw: registry_lookup(registry, **kw),
        ),
        make_tool(
            "check_enrichment",
            "Try a set of additions without submitting: merges them into the reviewed IR, "
            "validates it and dry-runs Terraform generation. Returns ok, problems (all must be "
            "fixed) and warnings.",
            schema,
            check_enrichment,
        ),
    ]
    if kb is not None:
        kb_id, client = kb
        tools.append(
            make_tool(
                "kb_search",
                KB_SEARCH_SPEC["description"],
                KB_SEARCH_SPEC["input_schema"],
                lambda **kw: kb_search(kb_id=kb_id, client=client, registry=registry, **kw),
            )
        )
    submit = SubmitTool(
        "submit_enrichment",
        "Submit the final additions (the same ones check_enrichment accepted) and notes.",
        schema,
        check=lambda answer: assessed(answer).problems,
        max_rejections=3,
    )
    return tools, submit, cache_


REPAIR_NOTE = """

This is a repair run. Your previous additions produced Terraform that failed the checks listed
in <repair_feedback>. Start from your previous additions and change only what the errors call
for. The generation tools are deterministic, so the Terraform changes only if your additions
change. If an error can't be fixed by supporting resources, say so in `notes`."""


def prompt_for(
    reviewed: dict[str, Any],
    architecture: dict[str, Any],
    repair: dict[str, Any] | None = None,
) -> str:
    text = (
        "Add the supporting resources this architecture needs.\n\n"
        + data_block("reviewed_ir", reviewed)
        + "\n\n"
        + data_block("architecture_analysis", architecture)
    )
    if repair:
        text += REPAIR_NOTE + "\n\n" + data_block("repair_feedback", repair)
    return text


def previous_additions(store: ArtifactStore, reviewed: dict[str, Any]) -> dict[str, Any] | None:
    """What an earlier run added (the inferred resources and its questions), if there was one."""
    if not store.exists(ENRICHED_KEY):
        return None
    enriched = store.read_json(ENRICHED_KEY)
    asked = {q["id"] for q in reviewed["questions"]}
    return {
        "resources": [r for r in enriched["resources"] if r.get("origin") == "inferred"],
        "questions": [q for q in enriched["questions"] if q["id"] not in asked],
    }


def run_requirements(
    store: ArtifactStore,
    *,
    registry: Registry,
    context: GenerationContext,
    kb: tuple[str, Any] | None = None,
    settings: AgentSettings | None = None,
    model: Any = None,
    overwrite: bool = False,
    feedback: list[str] | None = None,
) -> AgentRun:
    """Run the agent; writes ir/enriched.json, analysis/dependencies.json and the run record.

    kb: (knowledge base id, bedrock-agent-runtime client) to offer kb_search; None leaves it out.
    feedback: errors from a failed attempt (repair mode). The prompt then also carries the
    additions of the previous run (from ir/enriched.json), which this run replaces.
    Raises AgentError (after recording the run) if no proposal was accepted.
    """
    reviewed = load_reviewed(store)
    architecture = store.read_json(ARCHITECTURE_KEY)
    repair = None
    if feedback:
        repair = {"errors": feedback, "previous_additions": previous_additions(store, reviewed)}
    tools, submit, assessments = _tools(reviewed, registry=registry, context=context, kb=kb)
    try:
        run = run_agent(
            settings=settings or AgentSettings.for_agent("requirements"),
            system_prompt=SYSTEM_PROMPT,
            prompt=prompt_for(reviewed, architecture, repair),
            submit=submit,
            tools=tools,
            model=model,
        )
    except AgentError as e:
        record_run(store, e.run)
        raise
    accepted = assessments[json.dumps(run.output, sort_keys=True)]
    store.write_json(ENRICHED_KEY, accepted.enriched, overwrite=overwrite)
    store.write_json(DEPENDENCIES_KEY, accepted.dependencies, overwrite=overwrite)
    record_run(store, run)
    return run
