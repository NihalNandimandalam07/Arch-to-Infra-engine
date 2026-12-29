"""Compute tool: ec2_instance -> compute-ec2; autoscaling_group -> compute-asg."""

from __future__ import annotations

from typing import Any

from .common import (
    GenerationResult,
    IRView,
    ref_instance_profile,
    ref_kms_arn,
    ref_sg_id,
    ref_subnet_id,
    ref_target_group_arn,
)

DEFAULT_INSTANCE_TYPE = "t3.micro"
DEFAULT_OS = "amazon-linux-2023"


def generate_compute(view: IRView) -> GenerationResult:
    result = GenerationResult("compute")
    for asg in view.of_type("autoscaling_group"):
        _asg(view, result, asg["id"])
    for ec2 in view.of_type("ec2_instance"):
        _ec2(view, result, ec2["id"])
    return result


def _asg(view: IRView, result: GenerationResult, rid: str) -> None:
    props = view.props(rid)
    group: dict[str, Any] = {
        "name": view.name("autoscaling_group", rid),
        "launch_template_name": view.name(
            "launch_template", rid, component=view.component("autoscaling_group", rid)
        ),
        "ir_resource_id": rid,
    }
    min_size, max_size = props.get("min_size"), props.get("max_size")
    if min_size is None:
        min_size = 2 if view.env == "prod" else 1
        result.decide(rid, f"min_size not given: {min_size}")
    if max_size is None:
        max_size = max(min_size, 2) * 2
        result.decide(rid, f"max_size not given: {max_size}")
    group.update(min_size=min_size, max_size=max_size)
    if "desired_capacity" in props:
        group["desired_capacity"] = props["desired_capacity"]
    else:
        result.decide(rid, f"desired_capacity not given: starts at min_size ({min_size})")

    inputs = {
        "autoscaling_group": group,
        "instance": _instance(view, result, rid, props),
        **_placement(view, result, rid),
        "target_group_arns": _target_groups(view, rid),
        "tags": view.tags(),
    }
    view.call(result, rid, "compute-asg", inputs, [rid])


def _ec2(view: IRView, result: GenerationResult, rid: str) -> None:
    props = view.props(rid)
    instance = {
        "name": view.name("ec2_instance", rid),
        "ir_resource_id": rid,
        **_instance(view, result, rid, props),
        "count": props.get("count", 1),
    }
    inputs = {
        "instance": instance,
        **_placement(view, result, rid),
        "target_group_arns": _target_groups(view, rid),
        "tags": view.tags(),
    }
    view.call(result, rid, "compute-ec2", inputs, [rid])


def _instance(view: IRView, result: GenerationResult, rid: str, props: dict) -> dict[str, Any]:
    instance_type = props.get("instance_type")
    if instance_type is None:
        instance_type = DEFAULT_INSTANCE_TYPE
        result.decide(rid, f"instance_type not given: {instance_type}")
    os = props.get("os", "unknown")
    if os == "unknown":
        os = DEFAULT_OS
        result.decide(rid, f"operating system not given: {os}")
    return {"instance_type": instance_type, "os": os}


def _placement(view: IRView, result: GenerationResult, rid: str) -> dict[str, Any]:
    """Subnets, security groups, instance profile and EBS key of a server or server group."""
    vpc = view.vpc_of(rid)
    drawn_in = view.nearest(rid, "subnet")
    tier = view.props(drawn_in).get("tier") if drawn_in else "private_app"
    subnets = view.subnets(vpc, tier) if vpc else []
    if drawn_in is None:
        result.decide(rid, "not drawn in a subnet: placed in the private_app subnets")
    if len(subnets) > 1:
        result.decide(rid, f"spread over every {tier} subnet ({len(subnets)} zones)")
    if not subnets:
        result.problem("blocking", rid, f"no {tier} subnets to place the servers in", "engineer")
    if tier == "public":
        result.problem("warning", rid, "servers in a public subnet (they get no public IP)")

    sgs = view.attached("security_group", rid)
    if not sgs:
        result.problem("blocking", rid, "no security group is attached to the servers")

    roles = [r for r in view.attached("iam_role", rid) if view.props(r).get("assumed_by") == "ec2"]
    if not roles:
        result.problem("blocking", rid, "no IAM role (assumed_by ec2) is attached to the servers")
    elif len(roles) > 1:
        result.problem("blocking", rid, f"servers can have one role, the IR attaches {roles}")

    keys = view.keys_encrypting(rid)
    if not keys:
        result.problem("blocking", rid, "no KMS key encrypts the servers' disks")

    return {
        "subnet_ids": [ref_subnet_id(view, s) for s in subnets],
        "security_group_ids": [ref_sg_id(view, sg) for sg in sgs],
        "instance_profile_name": ref_instance_profile(view, roles[0]) if roles else None,
        "kms_key_arn": ref_kms_arn(view, keys[0]) if keys else None,
    }


def _target_groups(view: IRView, rid: str) -> list:
    """Target groups of the load balancers that send traffic to these servers."""
    return [
        ref_target_group_arn(view, link["from"], rid)
        for link in view.links(dst=rid)
        if view.type_of(link["from"]) == "alb"
    ]
