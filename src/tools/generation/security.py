"""Security & IAM tool: security_group -> security-sg (rules from the IR and its links);
iam_role -> security-iam-role; kms_key -> security-kms."""

from __future__ import annotations

from typing import Any

from .common import (
    KMS_CALL,
    GenerationResult,
    IRView,
    label,
    ref_bucket_arn,
    ref_kms_arn,
    ref_log_group_arn,
    ref_vpc_id,
    safe_description,
    sg_call,
)

INTERNET = "0.0.0.0/0"
# Port used for a link that names a protocol but no port.
PROTOCOL_PORTS = {"https": 443, "http": 80, "postgres": 5432, "mysql": 3306, "ssh": 22}
# Link kinds that open network paths. Replication and logging are done by AWS services.
NETWORK_LINKS = ("traffic", "data", "management")
SERVER_TYPES = ("autoscaling_group", "ec2_instance")


def generate_security(view: IRView) -> GenerationResult:
    result = GenerationResult("security")
    _security_groups(view, result)
    for role in view.of_type("iam_role"):
        _role(view, result, role["id"])
    _kms_keys(view, result)
    return result


# ---- security groups --------------------------------------------------------------------------


class _Rules:
    """Ingress/egress rules per security group, without duplicates."""

    def __init__(self) -> None:
        self.ingress: dict[str, list[dict[str, Any]]] = {}
        self.egress: dict[str, list[dict[str, Any]]] = {}
        self._seen: set[tuple] = set()

    def add(self, direction: str, sg: str, rule: dict[str, Any]) -> None:
        peer = next(v for k, v in rule.items() if k.startswith(("from_", "to_")))
        key = (direction, sg, rule["port"], rule.get("protocol", "tcp"), peer)
        if key in self._seen:
            return
        self._seen.add(key)
        (self.ingress if direction == "ingress" else self.egress).setdefault(sg, []).append(rule)


def _security_groups(view: IRView, result: GenerationResult) -> None:
    rules = _Rules()
    for sg in view.of_type("security_group"):
        _ir_ingress(view, result, rules, sg["id"])
    for link in view.links():
        _link_rules(view, result, rules, link)
    _standard_rules(view, result, rules)

    by_vpc: dict[str, list[str]] = {}
    for sg in view.of_type("security_group"):
        by_vpc.setdefault(view.vpc_of(sg["id"]) or "?", []).append(sg["id"])

    for vpc, sgs in sorted(by_vpc.items()):
        groups = {}
        for sg in sgs:
            ingress = rules.ingress.get(sg, [])
            attached = view.props(sg).get("attached_to", [])
            if not attached:
                result.problem("warning", sg, "the security group is attached to nothing")
            groups[sg] = {
                "name": view.name("security_group", sg),
                "description": safe_description(
                    label(view, sg) + (f" ({', '.join(attached)})" if attached else "")
                ),
                "ir_resource_id": sg,
                "internet_facing": any(r.get("from_cidr", "").endswith("/0") for r in ingress),
                "ingress": ingress,
                "egress": rules.egress.get(sg, []),
            }
        inputs = {"vpc_id": ref_vpc_id(vpc), "security_groups": groups, "tags": view.tags()}
        view.call(result, sg_call(vpc), "security-sg", inputs, sgs)


def _ir_ingress(view: IRView, result: GenerationResult, rules: _Rules, sg: str) -> None:
    """Rules the IR lists on the security group itself."""
    for rule in view.props(sg).get("ingress", []):
        out: dict[str, Any] = {"port": rule["port"], "protocol": rule["protocol"]}
        if "from_cidr" in rule:
            out["from_cidr"] = rule["from_cidr"]
        else:
            peers = _peer_groups(view, result, sg, rule["from_resource"])
            if peers is None:
                continue
            for peer in peers:
                rules.add("ingress", sg, {**out, **peer, **_link_id(rule)})
            continue
        rules.add("ingress", sg, {**out, **_link_id(rule)})


def _link_id(rule: dict[str, Any]) -> dict[str, str]:
    return {"derived_from_link": rule["derived_from_link"]} if "derived_from_link" in rule else {}


def _peer_groups(view, result, sg, source) -> list[dict[str, str]] | None:
    """`from_resource` as module peers: a group, the groups of a resource, or the internet."""
    kind = view.type_of(source)
    if kind == "security_group":
        groups = [source]
    elif kind == "external_actor":
        if view.props(source).get("kind") == "internet_users":
            return [{"from_cidr": INTERNET}]
        result.problem(
            "blocking", sg, f"{source} is not the internet: give its CIDR range", "engineer"
        )
        return None
    else:
        groups = view.attached("security_group", source)
    groups = [g for g in groups if view.vpc_of(g) == view.vpc_of(sg)]
    if not groups:
        result.problem("blocking", sg, f"{source} has no security group in the same VPC")
        return None
    return [{"from_group": g} for g in groups]


def _link_rules(view: IRView, result: GenerationResult, rules: _Rules, link: dict) -> None:
    """A link from A to B opens B's groups to A's groups, and A's groups out to B's."""
    if link["kind"] not in NETWORK_LINKS:
        return
    src, dst = link["from"], link["to"]
    src_sgs = view.attached("security_group", src)
    dst_sgs = view.attached("security_group", dst)
    if not src_sgs and not dst_sgs:
        return

    port = link.get("port") or PROTOCOL_PORTS.get(link.get("protocol", ""))
    if port is None:
        result.problem(
            "blocking", link["id"], "the link has no port and no known protocol", "engineer"
        )
        return
    if "port" not in link:
        result.decide(link["id"], f"no port on the link: {port} ({link.get('protocol')})")

    base = {"port": port, "protocol": "tcp", "derived_from_link": link["id"]}
    if dst_sgs:
        if src_sgs:
            for d in dst_sgs:
                for s in src_sgs:
                    rules.add("ingress", d, {**base, "from_group": s})
            for s in src_sgs:
                for d in dst_sgs:
                    rules.add("egress", s, {**base, "to_group": d})
        elif view.type_of(src) == "external_actor":
            peers = _peer_groups(view, result, dst_sgs[0], src)
            for d in dst_sgs if peers else []:
                rules.add("ingress", d, {**base, **peers[0]})
        return

    # B has no security group: an AWS service (S3) reached over its public endpoint.
    for s in src_sgs:
        rules.add(
            "egress",
            s,
            {**base, "to_cidr": INTERNET, "description": f"HTTPS to {label(view, dst)} (AWS API)"},
        )
    result.decide(link["id"], f"{label(view, dst)} is reached over HTTPS through the NAT gateway")


def _standard_rules(view: IRView, result: GenerationResult, rules: _Rules) -> None:
    """Rules every design of this shape needs, though no diagram draws them."""
    for alb in view.of_type("alb"):
        scheme = alb["properties"].get("scheme")
        public = scheme == "internet-facing" or (
            scheme is None
            and any(
                view.type_of(lnk["from"]) == "external_actor" for lnk in view.links(dst=alb["id"])
            )
        )
        if public:
            for sg in view.attached("security_group", alb["id"]):
                rules.add(
                    "ingress",
                    sg,
                    {
                        "port": 80,
                        "protocol": "tcp",
                        "from_cidr": INTERNET,
                        "description": "HTTP from the internet, redirected to HTTPS",
                    },
                )
            result.decide(alb["id"], "port 80 open to the internet, only to redirect to HTTPS")
    for server_type in SERVER_TYPES:
        for server in view.of_type(server_type):
            for sg in view.attached("security_group", server["id"]):
                rules.add(
                    "egress",
                    sg,
                    {
                        "port": 443,
                        "protocol": "tcp",
                        "to_cidr": INTERNET,
                        "description": "HTTPS to AWS APIs (SSM) and updates through NAT",
                    },
                )
            result.decide(server["id"], "servers may make HTTPS calls out (SSM, updates)")


# ---- IAM roles --------------------------------------------------------------------------------

_LEVELS = {"read": {"read"}, "write": {"write"}, "read_write": {"read", "write"}}


def _merge(a: str, b: str) -> str:
    both = _LEVELS[a] | _LEVELS[b]
    return "read_write" if both == {"read", "write"} else next(iter(both))


def _role(view: IRView, result: GenerationResult, rid: str) -> None:
    props = view.props(rid)
    assumed_by = props.get("assumed_by")
    if assumed_by == "vpc_flow_logs":
        result.decide(rid, "the network-vpc module creates the flow log role itself")
        return
    if assumed_by not in ("ec2", "rds_monitoring"):
        result.problem("blocking", rid, f"roles assumed by {assumed_by!r} are not supported")
        return

    attached = props.get("attached_to", [])
    buckets: dict[str, str] = {}
    keys: dict[str, dict[str, Any]] = {}
    log_groups: list[str] = []

    for access in props.get("access", []):
        target, level = access["target"], access["level"]
        kind = view.type_of(target)
        if kind == "s3_bucket":
            buckets[target] = _merge(buckets.get(target, level), level)
            for key in view.keys_encrypting(target):
                entry = keys.setdefault(key, {"level": level, "via": set()})
                entry["level"] = _merge(entry["level"], level)
                entry["via"].add("s3")
        elif kind == "cloudwatch_log_group":
            log_groups.append(target)
        else:
            result.problem(
                "warning", rid, f"access to {kind} {target} is not granted by IAM here; ignored"
            )

    for server in attached:
        for group in view.log_groups_of(server):
            if group not in log_groups:
                log_groups.append(group)
    if log_groups and assumed_by == "ec2":
        result.decide(rid, "the CloudWatch agent may write the servers' log groups")

    role: dict[str, Any] = {
        "name": view.name("iam_role", rid),
        "description": safe_description(
            label(view, rid) + (f" ({', '.join(attached)})" if attached else ""), 1000
        ),
        "ir_resource_id": rid,
        "assumed_by": assumed_by,
    }
    if assumed_by == "ec2":
        role["cloudwatch_agent"] = bool(log_groups)

    inputs = {
        "role": role,
        "access": {
            "s3_buckets": [
                {"bucket_arn": ref_bucket_arn(view, b), "level": lvl}
                for b, lvl in sorted(buckets.items())
            ],
            "kms_keys": [
                {
                    "key_arn": ref_kms_arn(view, k),
                    "level": e["level"],
                    "via_services": sorted(e["via"]),
                }
                for k, e in sorted(keys.items())
            ],
            "log_groups": [{"log_group_arn": ref_log_group_arn(view, g)} for g in log_groups],
        },
        "tags": view.tags(),
    }
    view.call(result, rid, "security-iam-role", inputs, [rid])


# ---- KMS keys ---------------------------------------------------------------------------------


def _kms_keys(view: IRView, result: GenerationResult) -> None:
    keys = view.of_type("kms_key")
    if not keys:
        return
    # Keys CloudWatch Logs must be allowed to use: the ones chosen for any log group.
    logs_keys = {view.logs_key(r["id"]) for r in view.of_type("vpc") + view.of_type("rds_instance")}
    for group in view.of_type("cloudwatch_log_group"):
        logs_keys.update(view.keys_encrypting(group["id"]))

    entries = {}
    for key in keys:
        rid = key["id"]
        encrypts = key["properties"].get("encrypts", [])
        if not encrypts:
            result.problem("warning", rid, "the key encrypts nothing")
        access = []
        if rid in logs_keys:
            access.append("cloudwatch_logs")
        if any(view.type_of(e) == "autoscaling_group" for e in encrypts):
            access.append("autoscaling")
        entries[rid] = {
            "alias": view.name("kms_key", rid),
            "description": safe_description(
                "Encrypts " + (", ".join(label(view, e) for e in encrypts) or "nothing yet"), 256
            ),
            "ir_resource_id": rid,
            "service_access": access,
        }
    view.call(
        result,
        KMS_CALL,
        "security-kms",
        {"keys": entries, "tags": view.tags()},
        [k["id"] for k in keys],
    )
