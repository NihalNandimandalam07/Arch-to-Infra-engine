"""Network tool: vpc, subnet, internet_gateway, nat_gateway -> network-vpc; alb -> network-alb."""

from __future__ import annotations

from typing import Any

from .common import (
    GenerationResult,
    IRView,
    Var,
    alb_log_prefix,
    ref_bucket_name,
    ref_kms_arn,
    ref_sg_id,
    ref_subnet_id,
    ref_vpc_id,
    target_group_name,
)

# Port used for a target when the link from the load balancer doesn't say.
_DEFAULT_PORTS = {"http": 80, "https": 443}


def generate_network(view: IRView) -> GenerationResult:
    result = GenerationResult("network")
    vpcs = view.of_type("vpc")
    for vpc in vpcs:
        _vpc(view, result, vpc["id"], several=len(vpcs) > 1)
    for alb in view.of_type("alb"):
        _alb(view, result, alb["id"])
    return result


# ---- VPC --------------------------------------------------------------------------------------


def _vpc(view: IRView, result: GenerationResult, vpc: str, several: bool) -> None:
    props = view.props(vpc)
    vpc_comp = view.component("vpc", vpc)
    # Route table names don't need the VPC in them unless there is more than one VPC.
    rt_prefix = f"{vpc_comp}-" if several and vpc_comp else ""

    if "cidr" not in props:
        result.problem("blocking", vpc, "the VPC has no CIDR range", "engineer")

    subnets: dict[str, Any] = {}
    route_tables: dict[str, Any] = {}
    nats = _nat_gateways(view, vpc)
    nat_by_az = {}
    for nat_id, nat in nats.items():
        az = view.props(nat["subnet"]).get("availability_zone")
        nat_by_az.setdefault(az, nat_id)

    for sid in view.subnets(vpc):
        sp = view.props(sid)
        missing = [k for k in ("cidr", "availability_zone", "tier") if k not in sp]
        if missing:
            result.problem("blocking", sid, f"the subnet has no {', '.join(missing)}", "engineer")
            continue
        rt = _route_table_for(view, result, sid, sp, nat_by_az, nats, route_tables, rt_prefix)
        subnets[sid] = {
            "name": view.name("subnet", sid),
            "cidr": sp["cidr"],
            "availability_zone": sp["availability_zone"],
            "tier": sp["tier"],
            "route_table": rt,
            "ir_resource_id": sid,
        }
    if not view.subnets(vpc):
        result.problem("blocking", vpc, "the VPC has no subnets")

    igws = [g["id"] for g in view.of_type("internet_gateway") if g.get("parent") == vpc]
    if len(igws) > 1:
        result.problem(
            "blocking", vpc, f"a VPC has one internet gateway, the IR has {igws}", "engineer"
        )
    if not igws and view.subnets(vpc, "public"):
        result.problem("blocking", vpc, "public subnets need an internet gateway in the VPC")

    inputs: dict[str, Any] = {
        "vpc": {"name": view.name("vpc", vpc), "cidr": props.get("cidr"), "ir_resource_id": vpc},
        "subnets": subnets,
        "internet_gateway": (
            {"name": view.name("internet_gateway", igws[0]), "ir_resource_id": igws[0]}
            if igws
            else None
        ),
        "nat_gateways": nats,
        "route_tables": route_tables,
        "flow_logs": _flow_logs(view, result, vpc, vpc_comp),
        "tags": view.tags(),
    }
    ids = [vpc, *subnets, *igws, *nats]
    view.call(result, vpc, "network-vpc", inputs, ids)


def _nat_gateways(view: IRView, vpc: str) -> dict[str, Any]:
    nats = {}
    for nat in view.of_type("nat_gateway"):
        subnet = view.nearest(nat["id"], "subnet")
        if subnet and view.vpc_of(subnet) == vpc:
            nats[nat["id"]] = {
                "name": view.name("nat_gateway", nat["id"]),
                "subnet": subnet,
                "ir_resource_id": nat["id"],
            }
    return nats


def _route_table_for(view, result, sid, sp, nat_by_az, nats, route_tables, rt_prefix) -> str:
    """public -> one shared table; app -> one per AZ through that AZ's NAT; data -> no internet."""
    tier, az = sp["tier"], sp["availability_zone"]
    if tier == "public":
        key, nat = "public", None
    elif tier == "private_data":
        key, nat = "data", None
    else:
        nat = nat_by_az.get(az)
        if nat is None and nats:
            nat = sorted(nats)[0]
            result.decide(
                sid,
                f"no NAT gateway in {az}: the subnet reaches the internet through {nat} "
                "in another zone (one zone failing cuts both off)",
            )
        elif nat is None:
            result.decide(sid, "no NAT gateway in the VPC: app servers have no internet access")
        key = f"app_{az[-1]}" if nat else "app"
    if key not in route_tables:
        comp = rt_prefix + key.replace("_", "-")
        table: dict[str, Any] = {"name": view.name("route_table", component=comp)}
        if nat:
            table["nat_gateway"] = nat
        route_tables[key] = table
    return key


def _flow_logs(view: IRView, result: GenerationResult, vpc: str, vpc_comp: str) -> dict[str, Any]:
    comp = f"{vpc_comp}-vpc-flow" if vpc_comp else "vpc-flow"
    key = view.logs_key(vpc)
    if key is None:
        result.problem(
            "blocking", vpc, "no KMS key for the VPC flow logs: add a kms_key that encrypts the VPC"
        )
    result.decide(vpc, "VPC flow logs are on (all traffic, kept 365 days), as the standard asks")
    return {
        "log_group_name": view.name("cloudwatch_log_group", component=comp),
        "role_name": view.name("iam_role", component=comp),
        "kms_key_arn": ref_kms_arn(view, key) if key else None,
    }


# ---- load balancer ----------------------------------------------------------------------------


def _alb(view: IRView, result: GenerationResult, alb: str) -> None:
    props = view.props(alb)
    vpc = view.vpc_of(alb)
    if vpc is None:
        result.problem("blocking", alb, "the load balancer is not placed in a VPC", "engineer")
        return

    scheme = props.get("scheme")
    if scheme is None:
        from_internet = any(
            view.type_of(link["from"]) == "external_actor" for link in view.links(dst=alb)
        )
        scheme = "internet-facing" if from_internet else "internal"
        result.decide(alb, f"scheme not given: {scheme}, from who sends it traffic")

    tier = "public" if scheme == "internet-facing" else "private_app"
    subnets = view.subnets(vpc, tier)
    if len(subnets) < 2:
        result.problem(
            "blocking",
            alb,
            f"a load balancer needs {tier} subnets in at least 2 zones; the VPC has {len(subnets)}",
            "engineer",
        )

    sgs = view.attached("security_group", alb)
    if not sgs:
        result.problem("blocking", alb, "no security group is attached to the load balancer")

    https_port = 443
    for listener in props.get("listeners", []):
        if listener["protocol"] == "HTTPS":
            https_port = listener["port"]
        elif listener["port"] != 80:
            result.problem(
                "warning", alb, f"HTTP listener on port {listener['port']} is not generated"
            )
    if not any(lst["protocol"] == "HTTPS" for lst in props.get("listeners", [])):
        result.decide(
            alb, "no HTTPS listener drawn: one is added on 443 (the standard asks for TLS)"
        )
    result.decide(alb, "HTTP on port 80 only redirects to HTTPS")

    if view.context.certificate_arn:
        certificate: Any = view.context.certificate_arn
    else:
        certificate = Var(
            "certificate_arn",
            "ARN of the ACM certificate for the HTTPS listener",
            f"arn:aws:acm:{view.region}:{view.account_id}:certificate/"
            "00000000-0000-0000-0000-000000000000",
        )
        result.problem(
            "warning",
            alb,
            "no certificate given: the Terraform asks for var.certificate_arn at plan time",
        )

    target_groups = _target_groups(view, result, alb)
    default = sorted(target_groups)[0] if target_groups else None
    if len(target_groups) > 1:
        result.problem(
            "blocking",
            alb,
            f"the load balancer sends traffic to {sorted(target_groups)}: say which paths go "
            "to which (path routing is not inferred)",
            "engineer",
        )

    bucket = view.logs_bucket()
    if bucket is None:
        result.problem(
            "blocking", alb, "no logs bucket (purpose 'logs') for the load balancer's access logs"
        )

    inputs = {
        "load_balancer": {
            "name": view.name("alb", alb),
            "scheme": scheme,
            "subnet_ids": [ref_subnet_id(view, s) for s in subnets],
            "security_group_ids": [ref_sg_id(view, sg) for sg in sgs],
            "ir_resource_id": alb,
        },
        "vpc_id": ref_vpc_id(vpc),
        "https_listener": {"certificate_arn": certificate, "port": https_port},
        "redirect_http": True,
        "target_groups": target_groups,
        "default_target_group": default,
        "access_logs": {
            "bucket": ref_bucket_name(view, bucket) if bucket else None,
            "prefix": alb_log_prefix(view, alb),
        },
        "tags": view.tags(),
    }
    view.call(result, alb, "network-alb", inputs, [alb])


def _target_groups(view: IRView, result: GenerationResult, alb: str) -> dict[str, Any]:
    groups: dict[str, Any] = {}
    for link in view.links(src=alb):
        target = link["to"]
        if view.type_of(target) not in ("autoscaling_group", "ec2_instance"):
            result.problem(
                "warning", alb, f"link {link['id']} to {target} is not a server target; ignored"
            )
            continue
        port = link.get("port")
        if port is None:
            port = _DEFAULT_PORTS.get(link.get("protocol", ""), 80)
            result.decide(target, f"link {link['id']} has no port: the servers listen on {port}")
        groups[target] = {
            "name": target_group_name(view, target),
            "port": port,
            "protocol": "HTTPS" if link.get("protocol") == "https" else "HTTP",
            "ir_resource_id": target,
        }
    if not groups:
        result.problem("blocking", alb, "the load balancer sends traffic to no servers")
    return groups
