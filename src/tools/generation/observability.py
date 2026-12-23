"""Integration & Observability tool: cloudwatch_log_group, cloudwatch_alarm -> obs-cloudwatch."""

from __future__ import annotations

from typing import Any

from .common import (
    OBS_CALL,
    GenerationResult,
    IRView,
    Ref,
    label,
    log_group_name,
    ref_alb_arn,
    ref_kms_arn,
    ref_target_group_arn,
)

DEFAULT_RETENTION_DAYS = 365

# Alarm used when the IR names a target but no metric: (metric, threshold).
DEFAULT_METRICS = {
    "autoscaling_group": ("CPUUtilization", 80),
    "ec2_instance": ("StatusCheckFailed", 0),
    "rds_instance": ("CPUUtilization", 80),
    "alb": ("HTTPCode_ELB_5XX_Count", 10),
}
# Metrics where a *low* value is the problem.
LOW_IS_BAD = {
    "FreeStorageSpace",
    "FreeableMemory",
    "CPUCreditBalance",
    "BurstBalance",
    "HealthyHostCount",
}
# Metrics of a load balancer's target group, asked for on the servers behind it.
TARGET_GROUP_METRICS = {"HealthyHostCount", "UnHealthyHostCount", "RequestCountPerTarget"}


def generate_observability(view: IRView) -> GenerationResult:
    result = GenerationResult("observability")
    groups = view.of_type("cloudwatch_log_group")
    alarms = view.of_type("cloudwatch_alarm")
    if not groups and not alarms:
        return result

    inputs: dict[str, Any] = {
        "log_groups": {g["id"]: _log_group(view, result, g["id"]) for g in groups},
        "alarms": {},
        "tags": view.tags(),
    }
    if groups:
        inputs["kms_key_arn"] = _logs_key(view, result, [g["id"] for g in groups])
    for alarm in alarms:
        spec = _alarm(view, result, alarm["id"])
        if spec:
            inputs["alarms"][alarm["id"]] = spec
    if view.context.alarm_topic_arns:
        inputs["alarm_topic_arns"] = list(view.context.alarm_topic_arns)
    elif alarms:
        result.problem("warning", alarms[0]["id"], "no SNS topic given: alarms notify no one")

    ids = [g["id"] for g in groups] + [a["id"] for a in alarms]
    view.call(result, OBS_CALL, "obs-cloudwatch", inputs, ids)
    return result


def _log_group(view: IRView, result: GenerationResult, rid: str) -> dict[str, Any]:
    retention = view.props(rid).get("retention_days")
    if retention is None:
        retention = DEFAULT_RETENTION_DAYS
        result.decide(rid, f"retention not given: {retention} days")
    if not view.component("cloudwatch_log_group", rid):
        result.decide(rid, f"the id names no component: log group {log_group_name(view, rid)}")
    return {
        "name": log_group_name(view, rid),
        "ir_resource_id": rid,
        "retention_days": retention,
        "deletion_protection": view.env == "prod",
    }


def _logs_key(view: IRView, result: GenerationResult, groups: list[str]) -> Ref | None:
    """The module encrypts all its log groups with one key."""
    keys = sorted({k for g in groups for k in view.keys_encrypting(g)})
    if not keys:
        result.problem("blocking", groups[0], "no KMS key encrypts the log groups")
        return None
    if len(keys) > 1:
        result.problem(
            "warning", groups[0], f"log groups use different keys {keys}: {keys[0]} is used for all"
        )
    unencrypted = [g for g in groups if not view.keys_encrypting(g)]
    if unencrypted:
        result.decide(", ".join(unencrypted), f"encrypted with {keys[0]} like the other groups")
    return ref_kms_arn(view, keys[0])


def _alarm(view: IRView, result: GenerationResult, rid: str) -> dict[str, Any] | None:
    props = view.props(rid)
    target_id = props.get("target")
    kind = view.type_of(target_id) if target_id else None
    if kind not in DEFAULT_METRICS:
        result.problem(
            "blocking",
            rid,
            f"an alarm needs a server, database or load balancer target; got {target_id!r}",
        )
        return None

    metric = props.get("metric")
    threshold = props.get("threshold")
    if metric is None:
        metric, default_threshold = DEFAULT_METRICS[kind]
        result.decide(rid, f"metric not given: {metric}")
        if threshold is None:
            threshold = default_threshold
    if threshold is None:
        result.problem("blocking", rid, f"the alarm on {metric} has no threshold")
        return None

    target = _target(view, result, rid, kind, target_id, metric)
    if target is None:
        return None
    low = metric in LOW_IS_BAD
    statistic = (
        "Sum"
        if metric.endswith("Count") and metric != "HealthyHostCount"
        else ("Minimum" if low else "Average")
    )
    comparison = "LessThanThreshold" if low else "GreaterThanThreshold"
    words = "below" if low else "above"
    return {
        "name": view.name("cloudwatch_alarm", rid),
        "ir_resource_id": rid,
        "description": f"{label(view, target_id)}: {metric} ({statistic.lower()}) {words} "
        f"{_number(threshold)} for 3 periods of 5 minutes.",
        "target": target,
        "metric": metric,
        "threshold": threshold,
        "statistic": statistic,
        "comparison": comparison,
    }


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _target(view, result, rid, kind, target_id, metric) -> dict[str, Any] | None:
    if metric in TARGET_GROUP_METRICS and kind in ("autoscaling_group", "ec2_instance"):
        albs = [
            lnk["from"] for lnk in view.links(dst=target_id) if view.type_of(lnk["from"]) == "alb"
        ]
        if not albs:
            result.problem(
                "blocking", rid, f"{metric} needs a load balancer in front of {target_id}"
            )
            return None
        result.decide(rid, f"{metric} is measured on {albs[0]}'s target group for {target_id}")
        return {
            "type": "target_group",
            "id": ref_target_group_arn(view, albs[0], target_id),
            "load_balancer_arn": ref_alb_arn(view, albs[0]),
        }
    if kind == "autoscaling_group":
        name = view.name("autoscaling_group", target_id)
        return {"type": kind, "id": Ref(target_id, "autoscaling_group_name", name)}
    if kind == "rds_instance":
        name = view.name("rds_instance", target_id)
        return {"type": kind, "id": Ref(target_id, "db_instance_identifier", name)}
    if kind == "alb":
        return {"type": kind, "id": ref_alb_arn(view, target_id)}
    # ec2_instance: one alarm watches one server, the first.
    if view.props(target_id).get("count", 1) > 1:
        result.problem("warning", rid, f"the alarm watches only the first of {target_id}'s servers")
    return {"type": kind, "id": Ref(target_id, "instance_ids", "i-0123456789abcdef0", 0)}
