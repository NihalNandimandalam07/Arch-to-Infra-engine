"""Semantic validation of an Architecture IR.

schema.json checks the *shape* of an IR. This module checks that it makes *sense*:

- every id referenced anywhere exists and points at the right kind of thing;
- containment is valid (subnets in VPCs, NAT gateways in subnets) and has no cycles;
- network ranges are consistent (subnets inside their VPC, no overlaps, AZs in the region);
- resource settings are coherent (e.g. ASG min <= desired <= max);
- stage rules hold (e.g. blocking questions answered once the IR is reviewed).

Usage:
    issues = validate_ir(ir)    # every issue, errors and warnings
    warnings = check_ir(ir)     # raises IRValidationError if there is any error

Errors make an IR unusable for the next stage. Warnings are shown to the reviewer
(e.g. in the review email) but do not block.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker

from . import load_schema

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class Issue:
    """One finding. `path` is a JSON Pointer into the IR, e.g. /resources/3/parent."""

    severity: Severity
    code: str
    path: str
    message: str


class IRValidationError(ValueError):
    """Raised by check_ir() when an IR has at least one error."""

    def __init__(self, issues: list[Issue]):
        self.issues = issues
        errors = [i for i in issues if i.severity == "error"]
        summary = "; ".join(f"{i.path}: {i.message}" for i in errors[:5])
        more = f" (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        super().__init__(f"{len(errors)} IR error(s): {summary}{more}")


def validate_ir(ir: dict[str, Any]) -> list[Issue]:
    """Return every issue in the IR.

    Schema errors are returned on their own: the semantic checks assume a well-formed IR.
    """
    schema_issues = [
        Issue("error", "schema", _pointer(e.absolute_path), e.message)
        for e in _schema_validator().iter_errors(ir)
    ]
    if schema_issues:
        return schema_issues
    return _Checker(ir).run()


def check_ir(ir: dict[str, Any]) -> list[Issue]:
    """Raise IRValidationError if the IR has errors; otherwise return its warnings."""
    issues = validate_ir(ir)
    if any(i.severity == "error" for i in issues):
        raise IRValidationError(issues)
    return issues


@cache
def _schema_validator() -> Draft202012Validator:
    return Draft202012Validator(load_schema(), format_checker=FormatChecker())


def _pointer(parts: Any) -> str:
    return "/" + "/".join(str(p) for p in parts)


# ---------------------------------------------------------------------------
# Rules (data, so they are easy to read and extend)
# ---------------------------------------------------------------------------

_COLLECTIONS = ("groups", "resources", "links", "questions")

# Which kind of item a resource may be placed in. "group" = any diagram group (region, AZ, tier).
_NETWORK_PLACEMENT = frozenset({"vpc", "subnet", "group"})
_ALLOWED_PARENTS: dict[str, frozenset[str]] = {
    "vpc": frozenset({"group"}),
    "subnet": frozenset({"vpc"}),
    "internet_gateway": frozenset({"vpc"}),
    "nat_gateway": frozenset({"subnet"}),
    "security_group": frozenset({"vpc"}),
    "alb": _NETWORK_PLACEMENT,
    "ec2_instance": _NETWORK_PLACEMENT,
    "autoscaling_group": _NETWORK_PLACEMENT,
    "rds_instance": _NETWORK_PLACEMENT,
}

# Types that cannot exist without a parent.
_PARENT_REQUIRED = frozenset({"subnet", "internet_gateway", "nat_gateway", "security_group"})

# Regional services: often drawn inside a VPC box, but they are not deployed into one.
_REGIONAL_TYPES = frozenset(
    {
        "external_actor",
        "s3_bucket",
        "iam_role",
        "kms_key",
        "cloudwatch_log_group",
        "cloudwatch_alarm",
    }
)

# AWS limits for VPC and subnet IPv4 CIDR blocks.
_MIN_PREFIX, _MAX_PREFIX = 16, 28


# ---------------------------------------------------------------------------
# Checker
# ---------------------------------------------------------------------------


class _Checker:
    def __init__(self, ir: dict[str, Any]):
        self.ir = ir
        self.issues: list[Issue] = []
        self.past_review = ir["stage"] in ("reviewed", "enriched")
        # id -> (collection, index, item). The first occurrence wins if ids are duplicated.
        self.index: dict[str, tuple[str, int, dict[str, Any]]] = {}

    def run(self) -> list[Issue]:
        self._index_ids()
        self._check_references()
        self._check_parent_cycles()
        self._check_containment()
        self._check_network()
        self._check_resource_settings()
        self._check_stage_rules()
        return self.issues

    # -- helpers ------------------------------------------------------------

    def _add(self, severity: Severity, code: str, path: str, message: str) -> None:
        self.issues.append(Issue(severity, code, path, message))

    def _type_of(self, item_id: str) -> str:
        """'group', 'link', 'question', or the resource type (e.g. 'vpc')."""
        collection, _, item = self.index[item_id]
        if collection == "resources":
            return item["type"]
        return collection.removesuffix("s")

    def _ref(
        self,
        path: str,
        target: str,
        allowed: frozenset[str] | set[str],
        what: str,
        severity: Severity = "error",
    ) -> None:
        """Check that `target` exists and is of an allowed kind.

        `allowed` holds kinds from _type_of(), plus "resource" (any resource) or "any".
        """
        if target not in self.index:
            self._add(severity, "unknown_reference", path, f"{what} '{target}' does not exist")
            return
        if "any" in allowed:
            return
        collection = self.index[target][0]
        actual = self._type_of(target)
        if actual in allowed or ("resource" in allowed and collection == "resources"):
            return
        expected = " or ".join(sorted(allowed))
        self._add(
            severity,
            "wrong_reference_type",
            path,
            f"{what} '{target}' is a {actual}; expected {expected}",
        )

    def _ancestors(self, item_id: str) -> Iterator[str]:
        """Yield parent, grandparent, ... of an item. Stops on missing ids and cycles."""
        seen = {item_id}
        entry = self.index.get(item_id)
        current = entry[2].get("parent") if entry else None
        while current is not None and current in self.index and current not in seen:
            yield current
            seen.add(current)
            current = self.index[current][2].get("parent")

    def _nearest(self, item_id: str, resource_type: str) -> str | None:
        """Closest ancestor of the given resource type, if any."""
        return next(
            (a for a in self._ancestors(item_id) if self._type_of(a) == resource_type), None
        )

    # -- checks -------------------------------------------------------------

    def _index_ids(self) -> None:
        """All ids share one namespace, so a reference is never ambiguous."""
        for collection in _COLLECTIONS:
            for i, item in enumerate(self.ir[collection]):
                item_id = item["id"]
                if item_id in self.index:
                    other_collection, other_index, _ = self.index[item_id]
                    self._add(
                        "error",
                        "duplicate_id",
                        f"/{collection}/{i}/id",
                        f"id '{item_id}' is already used at /{other_collection}/{other_index}",
                    )
                else:
                    self.index[item_id] = (collection, i, item)

    def _check_references(self) -> None:
        for i, group in enumerate(self.ir["groups"]):
            if "parent" in group:
                self._ref(f"/groups/{i}/parent", group["parent"], {"group"}, "parent")

        for i, resource in enumerate(self.ir["resources"]):
            base = f"/resources/{i}"
            if "parent" in resource:
                self._ref(f"{base}/parent", resource["parent"], {"group", "resource"}, "parent")
            for j, group_id in enumerate(resource.get("groups", [])):
                self._ref(f"{base}/groups/{j}", group_id, {"group"}, "group")
            self._check_property_references(f"{base}/properties", resource)

        for i, link in enumerate(self.ir["links"]):
            for end in ("from", "to"):
                self._ref(f"/links/{i}/{end}", link[end], {"resource"}, f"link '{end}'")
            if link["from"] == link["to"]:
                self._add(
                    "error",
                    "self_link",
                    f"/links/{i}",
                    "a link cannot connect a resource to itself",
                )

        for i, question in enumerate(self.ir["questions"]):
            # After review, an answered question may point at something the engineer removed
            # (e.g. "Remove the unknown icon"). Keep it as a warning: the history is still useful.
            answered = bool((question.get("answer") or "").strip())
            severity: Severity = "warning" if self.past_review and answered else "error"
            for j, related in enumerate(question["related_ids"]):
                self._ref(
                    f"/questions/{i}/related_ids/{j}", related, {"any"}, "related id", severity
                )

    def _check_property_references(self, base: str, resource: dict[str, Any]) -> None:
        props = resource["properties"]
        kind = resource["type"]

        def each(key: str, what: str) -> None:
            for j, target in enumerate(props.get(key, [])):
                self._ref(f"{base}/{key}/{j}", target, {"resource"}, what)

        if kind == "security_group":
            each("attached_to", "attached_to")
            for j, rule in enumerate(props.get("ingress", [])):
                if "from_resource" in rule:
                    path = f"{base}/ingress/{j}/from_resource"
                    self._ref(path, rule["from_resource"], {"resource"}, "ingress source")
                if "derived_from_link" in rule:
                    path = f"{base}/ingress/{j}/derived_from_link"
                    self._ref(path, rule["derived_from_link"], {"link"}, "derived_from_link")
        elif kind == "iam_role":
            each("attached_to", "attached_to")
            for j, access in enumerate(props.get("access", [])):
                self._ref(
                    f"{base}/access/{j}/target", access["target"], {"resource"}, "access target"
                )
        elif kind == "kms_key":
            each("encrypts", "encrypts")
        elif kind == "cloudwatch_log_group" and "source" in props:
            self._ref(f"{base}/source", props["source"], {"resource"}, "log source")
        elif kind == "cloudwatch_alarm" and "target" in props:
            self._ref(f"{base}/target", props["target"], {"resource"}, "alarm target")

    def _check_parent_cycles(self) -> None:
        reported: set[frozenset[str]] = set()
        for collection in ("groups", "resources"):
            for i, item in enumerate(self.ir[collection]):
                chain: list[str] = []
                current: str | None = item["id"]
                while current is not None and current in self.index:
                    if current in chain:
                        loop = chain[chain.index(current) :]
                        # Report once per loop, on the item where the loop starts.
                        if chain[0] == current and frozenset(loop) not in reported:
                            reported.add(frozenset(loop))
                            self._add(
                                "error",
                                "parent_cycle",
                                f"/{collection}/{i}/parent",
                                "parent chain loops: " + " -> ".join([*loop, current]),
                            )
                        break
                    chain.append(current)
                    current = self.index[current][2].get("parent")

    def _check_containment(self) -> None:
        for i, resource in enumerate(self.ir["resources"]):
            kind, rid = resource["type"], resource["id"]
            path = f"/resources/{i}/parent"
            parent = resource.get("parent")

            if parent is None:
                if kind in _PARENT_REQUIRED:
                    # Diagrams are messy: tolerated at extraction, must be fixed by review.
                    severity: Severity = "error" if self.past_review else "warning"
                    self._add(
                        severity,
                        "missing_parent",
                        path,
                        f"{kind} '{rid}' must be placed in a parent",
                    )
                continue
            if parent not in self.index:
                continue  # already reported as unknown_reference

            parent_kind = self._type_of(parent)
            if kind in _ALLOWED_PARENTS and parent_kind not in _ALLOWED_PARENTS[kind]:
                allowed = " or ".join(sorted(_ALLOWED_PARENTS[kind]))
                self._add(
                    "error",
                    "invalid_parent",
                    path,
                    f"{kind} '{rid}' cannot be placed in {parent_kind} '{parent}'; "
                    f"allowed: {allowed}",
                )
            elif kind in _REGIONAL_TYPES and parent_kind in ("vpc", "subnet"):
                self._add(
                    "warning",
                    "regional_resource_in_network",
                    path,
                    f"{kind} '{rid}' is a regional service and is not deployed inside a "
                    f"{parent_kind}; its placement on the diagram is ignored",
                )

    def _check_network(self) -> None:
        region = self.ir["deployment"]["region"]
        networks: dict[str, tuple[int, ipaddress.IPv4Network]] = {}

        for i, resource in enumerate(self.ir["resources"]):
            kind = resource["type"]
            if kind not in ("vpc", "subnet"):
                continue
            base = f"/resources/{i}/properties"
            props = resource["properties"]

            if cidr := props.get("cidr"):
                try:
                    network = ipaddress.IPv4Network(cidr)  # strict: host bits must be zero
                except ValueError:
                    fixed = ipaddress.IPv4Network(cidr, strict=False)
                    self._add(
                        "error",
                        "cidr_not_network",
                        f"{base}/cidr",
                        f"{cidr} has host bits set; did you mean {fixed}?",
                    )
                else:
                    if not _MIN_PREFIX <= network.prefixlen <= _MAX_PREFIX:
                        self._add(
                            "error",
                            "cidr_size",
                            f"{base}/cidr",
                            f"{kind} CIDR must be between /{_MIN_PREFIX} and /{_MAX_PREFIX} "
                            f"(AWS limit); got /{network.prefixlen}",
                        )
                    networks[resource["id"]] = (i, network)

            az = props.get("availability_zone")
            if az and not (az.startswith(region) and len(az) == len(region) + 1):
                self._add(
                    "error",
                    "az_region_mismatch",
                    f"{base}/availability_zone",
                    f"availability zone {az} is not in deployment region {region}",
                )

        # Subnets must sit inside their VPC and must not overlap each other.
        subnets_by_vpc: dict[str, list[tuple[int, str, ipaddress.IPv4Network]]] = {}
        for resource in self.ir["resources"]:
            rid = resource["id"]
            if resource["type"] != "subnet" or rid not in networks:
                continue
            i, network = networks[rid]
            vpc_id = self._nearest(rid, "vpc")
            if vpc_id is None:
                continue
            if vpc_id in networks:
                vpc_network = networks[vpc_id][1]
                if not network.subnet_of(vpc_network):
                    self._add(
                        "error",
                        "subnet_outside_vpc",
                        f"/resources/{i}/properties/cidr",
                        f"subnet {network} is not inside VPC '{vpc_id}' ({vpc_network})",
                    )
            subnets_by_vpc.setdefault(vpc_id, []).append((i, rid, network))

        for subnets in subnets_by_vpc.values():
            for a, (_, a_id, a_net) in enumerate(subnets):
                for b_index, _, b_net in subnets[a + 1 :]:
                    if a_net.overlaps(b_net):
                        self._add(
                            "error",
                            "subnet_overlap",
                            f"/resources/{b_index}/properties/cidr",
                            f"subnet {b_net} overlaps subnet '{a_id}' ({a_net})",
                        )

    def _check_resource_settings(self) -> None:
        for i, resource in enumerate(self.ir["resources"]):
            kind, rid, props = resource["type"], resource["id"], resource["properties"]
            base = f"/resources/{i}/properties"

            if kind == "autoscaling_group":
                low, high = props.get("min_size"), props.get("max_size")
                desired = props.get("desired_capacity")
                if low is not None and high is not None and low > high:
                    self._add(
                        "error",
                        "asg_capacity",
                        f"{base}/min_size",
                        f"min_size {low} is greater than max_size {high}",
                    )
                if desired is not None and (
                    (low is not None and desired < low) or (high is not None and desired > high)
                ):
                    self._add(
                        "error",
                        "asg_capacity",
                        f"{base}/desired_capacity",
                        f"desired_capacity {desired} is outside min_size..max_size",
                    )

            elif kind == "nat_gateway":
                subnet = self._nearest(rid, "subnet")
                if subnet and self._subnet_tier(subnet) not in (None, "public"):
                    self._add(
                        "warning",
                        "nat_not_public",
                        f"/resources/{i}/parent",
                        f"NAT gateway '{rid}' is in non-public subnet '{subnet}'; "
                        "NAT gateways need a public subnet",
                    )

            elif kind == "rds_instance":
                subnet = self._nearest(rid, "subnet")
                if subnet and self._subnet_tier(subnet) == "public":
                    self._add(
                        "warning",
                        "rds_in_public_subnet",
                        f"/resources/{i}/parent",
                        f"database '{rid}' is drawn in public subnet '{subnet}'",
                    )

    def _subnet_tier(self, subnet_id: str) -> str | None:
        return self.index[subnet_id][2]["properties"].get("tier")

    def _check_stage_rules(self) -> None:
        stage = self.ir["stage"]

        # Who may have added an item depends on how far the IR has progressed.
        for collection in ("resources", "links"):
            for i, item in enumerate(self.ir[collection]):
                origin = item["origin"]
                if (origin == "inferred" and stage != "enriched") or (
                    origin == "engineer" and stage == "extracted"
                ):
                    self._add(
                        "error",
                        "origin_not_allowed_at_stage",
                        f"/{collection}/{i}/origin",
                        f"origin '{origin}' is not allowed at stage '{stage}'",
                    )

        blocking_targets = {
            related
            for question in self.ir["questions"]
            if question["severity"] == "blocking"
            for related in question["related_ids"]
        }
        for i, resource in enumerate(self.ir["resources"]):
            if resource["type"] != "unknown":
                continue
            if self.past_review:
                self._add(
                    "error",
                    "unresolved_unknown",
                    f"/resources/{i}",
                    f"unrecognized item '{resource['id']}' must be removed or replaced "
                    "during review",
                )
            elif resource["id"] not in blocking_targets:
                self._add(
                    "error",
                    "unknown_without_question",
                    f"/resources/{i}",
                    f"unrecognized item '{resource['id']}' needs a blocking question "
                    "for the reviewer",
                )

        if self.past_review:
            for i, question in enumerate(self.ir["questions"]):
                answered = bool((question.get("answer") or "").strip())
                if question["severity"] == "blocking" and not answered:
                    self._add(
                        "error",
                        "unanswered_blocking_question",
                        f"/questions/{i}/answer",
                        f"blocking question '{question['id']}' must be answered "
                        "before review is accepted",
                    )
