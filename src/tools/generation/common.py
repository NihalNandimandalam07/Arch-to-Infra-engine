"""Shared pieces of the six generation tools (DESIGN.md §9).

A generation tool reads an enriched IR and returns *module calls*: which approved module, which
version, and the inputs to give it. It never writes Terraform; the Assembly tool does that.

Three kinds of value can appear in a call's inputs:

- a literal (a name, a CIDR, a port), worked out here from the IR and naming.yaml;
- a `Ref` to another call's output, e.g. the VPC call's `subnet_ids["subnet_app_a"]`. Assembly
  renders it as `module.<call>.<output>[...]`, which also gives Terraform its build order;
- a `Var`, a value only the operator can give (an ACM certificate). Assembly renders it as a
  Terraform variable.

Every call is checked against its module's contract (module.json) before it is returned. A
`Ref` or `Var` can't be checked as-is, so it carries a *sample*: a made-up value of the right
shape (e.g. "subnet-..."), used only for that check.

Anything the IR doesn't say and a tool had to choose (a database engine version, a port) is
returned as a *decision*, so the reviewer sees it. Anything a tool can't choose safely is a
*problem*: "blocking" stops generation, "warning" is shown but doesn't.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from ir.validate import IRValidationError, check_ir
from tools import naming as naming_mod
from tools.registry import Registry, RegistryError

Severity = Literal["blocking", "warning"]
FixBy = Literal["requirements", "engineer"]


class GenerationError(ValueError):
    """The IR can't be generated from at all (wrong stage, invalid IR)."""


# ---- values that aren't literals ---------------------------------------------------------------


@dataclass(frozen=True)
class Ref:
    """Another module call's output: module.<call>.<output>[key]."""

    call: str
    output: str
    sample: Any = field(compare=False)
    key: str | int | None = None

    def to_dict(self) -> dict[str, Any]:
        ref: dict[str, Any] = {"call": self.call, "output": self.output}
        if self.key is not None:
            ref["key"] = self.key
        return {"$ref": ref}


@dataclass(frozen=True)
class Var:
    """A value the operator supplies: var.<name>."""

    name: str
    description: str
    sample: Any = field(compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {"$var": {"name": self.name, "description": self.description}}


def to_json(value: Any) -> Any:
    """Inputs with Ref/Var turned into plain JSON."""
    if isinstance(value, Ref | Var):
        return value.to_dict()
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    return value


def with_samples(value: Any) -> Any:
    """Inputs with every Ref/Var replaced by its sample, ready for contract validation."""
    if isinstance(value, Ref | Var):
        return value.sample
    if isinstance(value, dict):
        return {k: with_samples(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [with_samples(v) for v in value]
    return value


def iter_refs(value: Any) -> Iterator[Ref]:
    if isinstance(value, Ref):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from iter_refs(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from iter_refs(v)


# ---- results ----------------------------------------------------------------------------------


@dataclass
class ModuleCall:
    key: str  # the Terraform module block label
    module: str
    version: str
    inputs: dict[str, Any]
    ir_resource_ids: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "module": self.module,
            "version": self.version,
            "ir_resource_ids": self.ir_resource_ids,
            "inputs": to_json(self.inputs),
            # Informational: Terraform orders the work from the references themselves.
            "uses_outputs_of": sorted({r.call for r in iter_refs(self.inputs)} - {self.key}),
        }


@dataclass
class GenerationResult:
    tool: str
    calls: list[ModuleCall] = field(default_factory=list)
    decisions: list[dict[str, str]] = field(default_factory=list)
    problems: list[dict[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(p["severity"] == "blocking" for p in self.problems)

    def decide(self, resource: str, decision: str) -> None:
        self.decisions.append({"resource": resource, "decision": decision})

    def problem(self, severity: Severity, resource: str, message: str,
                fix_by: FixBy = "requirements") -> None:  # fmt: skip
        """fix_by: "requirements" if adding supporting resources can solve it, "engineer" if a
        fact the engine must not invent is missing from the diagram (a CIDR, a zone, the
        database engine, path routing, a link's port): only a person can supply it."""
        self.problems.append({"severity": severity, "resource": resource, "message": message,
                              "fix_by": fix_by})  # fmt: skip

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "ok": self.ok,
            "calls": [c.to_dict() for c in self.calls],
            "decisions": self.decisions,
            "problems": self.problems,
        }


# ---- context ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class GenerationContext:
    """What a job knows that the IR doesn't."""

    account_id: str
    certificate_arn: str | None = None  # ACM certificate for HTTPS listeners
    alarm_topic_arns: tuple[str, ...] = ()  # SNS topics alarms notify
    module_versions: dict[str, str] = field(default_factory=dict)  # pins; default = latest

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9]{12}", self.account_id):
            raise GenerationError("account_id must be 12 digits")


# ---- the IR, indexed --------------------------------------------------------------------------


class IRView:
    """An enriched IR with the lookups every tool needs."""

    def __init__(self, ir: dict[str, Any], context: GenerationContext, registry: Registry):
        if ir.get("stage") != "enriched":
            raise GenerationError(
                f"generation needs an enriched IR (stage 'enriched'), not {ir.get('stage')!r}"
            )
        try:
            check_ir(ir)
        except IRValidationError as e:
            raise GenerationError(f"the IR is not valid: {e}") from None
        self.ir = ir
        self.context = context
        self.registry = registry
        self.naming = naming_mod.load()
        self.by_id: dict[str, dict[str, Any]] = {r["id"]: r for r in ir["resources"]}
        self.deployment = ir["deployment"]
        self.prefix = self.deployment["name_prefix"]
        self.env = self.deployment["environment"]
        self.region = self.deployment["region"]
        self.account_id = context.account_id

    # resources

    def of_type(self, ir_type: str) -> list[dict[str, Any]]:
        return sorted(
            (r for r in self.ir["resources"] if r["type"] == ir_type), key=lambda r: r["id"]
        )

    def props(self, rid: str) -> dict[str, Any]:
        return self.by_id[rid]["properties"]

    def type_of(self, rid: str) -> str | None:
        resource = self.by_id.get(rid)
        return resource["type"] if resource else None

    def nearest(self, rid: str, ir_type: str) -> str | None:
        """The closest ancestor (or the resource itself) of the given type."""
        seen = set()
        current: str | None = rid
        while current and current not in seen:
            seen.add(current)
            if self.type_of(current) == ir_type:
                return current
            resource = self.by_id.get(current)
            current = resource.get("parent") if resource else None
        return None

    def vpc_of(self, rid: str) -> str | None:
        return self.nearest(rid, "vpc")

    def subnets(self, vpc: str, tier: str | None = None) -> list[str]:
        """Subnets of a VPC (optionally one tier), ordered by availability zone then id."""
        found = [
            s
            for s in self.of_type("subnet")
            if s.get("parent") == vpc and (tier is None or s["properties"].get("tier") == tier)
        ]
        found.sort(key=lambda s: (s["properties"].get("availability_zone", ""), s["id"]))
        return [s["id"] for s in found]

    def links(self, *, src: str | None = None, dst: str | None = None) -> list[dict[str, Any]]:
        """Links in id order, so results never depend on the order of the IR."""
        return [
            link
            for link in sorted(self.ir["links"], key=lambda lnk: lnk["id"])
            if (src is None or link["from"] == src) and (dst is None or link["to"] == dst)
        ]

    def attached(self, ir_type: str, rid: str) -> list[str]:
        """Security groups / roles whose attached_to lists rid."""
        return [
            r["id"] for r in self.of_type(ir_type) if rid in r["properties"].get("attached_to", [])
        ]

    def keys_encrypting(self, rid: str) -> list[str]:
        return [
            k["id"] for k in self.of_type("kms_key") if rid in k["properties"].get("encrypts", [])
        ]

    def log_groups_of(self, source: str) -> list[str]:
        return [
            g["id"]
            for g in self.of_type("cloudwatch_log_group")
            if g["properties"].get("source") == source
        ]

    def logs_key(self, source: str | None = None) -> str | None:
        """The KMS key for log groups (of `source`, if given): a key that encrypts one of its
        log groups, else a key that encrypts `source` itself (flow logs of a VPC), else any key
        that encrypts a log group."""
        if source:
            for group in self.log_groups_of(source):
                if keys := self.keys_encrypting(group):
                    return keys[0]
            if self.type_of(source) == "vpc" and (keys := self.keys_encrypting(source)):
                return keys[0]
        for group in self.of_type("cloudwatch_log_group"):
            if keys := self.keys_encrypting(group["id"]):
                return keys[0]
        return None

    def logs_bucket(self) -> str | None:
        buckets = [
            b["id"] for b in self.of_type("s3_bucket") if b["properties"].get("purpose") == "logs"
        ]
        return buckets[0] if buckets else None

    # names and tags

    def name(self, ir_type: str, rid: str = "", component: str | None = None) -> str:
        return self.naming.name(
            ir_type,
            rid,
            prefix=self.prefix,
            env=self.env,
            account_id=self.account_id,
            region=self.region,
            component=component,
        )

    def component(self, ir_type: str, rid: str) -> str:
        return self.naming.component(ir_type, rid)

    def tags(self) -> dict[str, str]:
        """Tags for a module's `tags` input. Modules set Name and A2IResourceId per resource."""
        tags = self.naming.tags(
            name="x", deployment=self.deployment, job_id=self.ir["job_id"], resource_id="x"
        )
        return {k: v for k, v in sorted(tags.items()) if k not in ("Name", "A2IResourceId")}

    # module calls

    def call(
        self,
        result: GenerationResult,
        key: str,
        module: str,
        inputs: dict[str, Any],
        ir_resource_ids: list[str],
    ) -> ModuleCall:
        """Add a module call to the result, checked against the module's contract."""
        pinned = self.context.module_versions.get(module)
        try:
            mv = self.registry.get(module, pinned)
        except RegistryError as e:
            result.problem("blocking", ir_resource_ids[0] if ir_resource_ids else key, str(e))
            mv = None
        call = ModuleCall(
            key, module, mv.version if mv else (pinned or "?"), inputs, ir_resource_ids
        )
        result.calls.append(call)
        if mv:
            # An input left empty by a missing fact (no CIDR -> vpc.cidr: None) is that fact's
            # problem: only an engineer can fix it too.
            missing_fact = any(p["fix_by"] == "engineer" and p["resource"] in ir_resource_ids
                               for p in result.problems)  # fmt: skip
            for p in mv.validate_inputs(with_samples(inputs)):
                result.problem(
                    "blocking",
                    ir_resource_ids[0] if ir_resource_ids else key,
                    f"{module} input {p['path']}: {p['message']}",
                    "engineer" if missing_fact else "requirements",
                )
        return call


# ---- references to other tools' calls ----------------------------------------------------------
# Call keys: a single-resource module uses the IR id (a Terraform-safe identifier). Modules that
# take many resources use a fixed key with a hyphen, which an IR id can never contain.

KMS_CALL = "kms-keys"
OBS_CALL = "observability"


def sg_call(vpc: str) -> str:
    return f"security-groups-{vpc}"


def _hex(seed: str, n: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:n]


def ref_vpc_id(vpc: str) -> Ref:
    return Ref(vpc, "vpc_id", "vpc-" + _hex(vpc, 17))


def ref_subnet_id(view: IRView, subnet: str) -> Ref:
    return Ref(view.vpc_of(subnet) or "?", "subnet_ids", "subnet-" + _hex(subnet, 17), subnet)


def ref_sg_id(view: IRView, sg: str) -> Ref:
    return Ref(sg_call(view.vpc_of(sg) or "?"), "security_group_ids", "sg-" + _hex(sg, 17), sg)


def ref_kms_arn(view: IRView, key: str) -> Ref:
    h = _hex(key, 32)
    uuid = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
    sample = f"arn:aws:kms:{view.region}:{view.account_id}:key/{uuid}"
    return Ref(KMS_CALL, "key_arns", sample, key)


def ref_role_arn(view: IRView, role: str) -> Ref:
    name = view.name("iam_role", role)
    return Ref(role, "role_arn", f"arn:aws:iam::{view.account_id}:role/{name}")


def ref_instance_profile(view: IRView, role: str) -> Ref:
    return Ref(role, "instance_profile_name", view.name("iam_role", role))


def ref_bucket_name(view: IRView, bucket: str) -> Ref:
    return Ref(bucket, "bucket_name", view.name("s3_bucket", bucket))


def ref_bucket_arn(view: IRView, bucket: str) -> Ref:
    return Ref(bucket, "bucket_arn", "arn:aws:s3:::" + view.name("s3_bucket", bucket))


def ref_alb_arn(view: IRView, alb: str) -> Ref:
    name = view.name("alb", alb)
    sample = (
        f"arn:aws:elasticloadbalancing:{view.region}:{view.account_id}:"
        f"loadbalancer/app/{name}/{_hex(alb, 16)}"
    )
    return Ref(alb, "alb_arn", sample)


def ref_target_group_arn(view: IRView, alb: str, target: str) -> Ref:
    sample = (
        f"arn:aws:elasticloadbalancing:{view.region}:{view.account_id}:"
        f"targetgroup/{target_group_name(view, target)}/{_hex(alb + target, 16)}"
    )
    return Ref(alb, "target_group_arns", sample, target)


def ref_log_group_arn(view: IRView, group: str) -> Ref:
    name = log_group_name(view, group)
    return Ref(
        OBS_CALL,
        "log_group_arns",
        f"arn:aws:logs:{view.region}:{view.account_id}:log-group:{name}",
        group,
    )


def target_group_name(view: IRView, target: str) -> str:
    """app servers asg_app -> shop-dev-app-tg."""
    comp = view.component(view.type_of(target) or "target_group", target)
    return view.name("target_group", target, component=comp)


def log_group_name(view: IRView, group: str) -> str:
    comp = view.component("cloudwatch_log_group", group) or "logs"
    return view.name("cloudwatch_log_group", group, component=comp)


def alb_log_prefix(view: IRView, alb: str) -> str:
    return "alb/" + (view.component("alb", alb) or "alb")


def s3_log_prefix(view: IRView, bucket: str) -> str:
    return "s3/" + (view.component("s3_bucket", bucket) or "bucket") + "/"


_DESCRIPTION_BAD = re.compile(r"[^A-Za-z0-9 ._:/()#,@+=&;{}!$*\[\]-]")


def safe_description(text: str, limit: int = 255) -> str:
    """Text security groups (and other AWS descriptions) accept."""
    cleaned = re.sub(r"\s+", " ", _DESCRIPTION_BAD.sub(" ", text)).strip()
    return cleaned[:limit].rstrip() or "Generated by arch-to-infra-engine"


def label(view: IRView, rid: str) -> str:
    return view.by_id[rid]["label"]
