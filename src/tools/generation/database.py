"""Database tool: rds_instance -> data-rds."""

from __future__ import annotations

import re
from typing import Any

from .common import GenerationResult, IRView, ref_kms_arn, ref_role_arn, ref_sg_id, ref_subnet_id

# Used when the diagram doesn't say. Current major versions the module accepts.
DEFAULT_ENGINE_VERSIONS = {"postgres": "16", "mysql": "8.0", "mariadb": "10.11"}
DEFAULT_INSTANCE_CLASS = "db.t4g.medium"
DEFAULT_STORAGE_GB = 20
STORAGE_GROWTH = 5  # storage may grow to 5x what is allocated


def generate_database(view: IRView) -> GenerationResult:
    result = GenerationResult("database")
    for rds in view.of_type("rds_instance"):
        _rds(view, result, rds["id"])
    return result


def _rds(view: IRView, result: GenerationResult, rid: str) -> None:
    props = view.props(rid)
    engine = props.get("engine", "unknown")
    if engine == "unknown":
        result.problem(
            "blocking",
            rid,
            "the database engine is not known (postgres, mysql, mariadb)",
            "engineer",
        )

    database: dict[str, Any] = {
        "name": view.name("rds_instance", rid),
        "ir_resource_id": rid,
        "engine": engine,
    }

    version = props.get("engine_version")
    if version is None and engine in DEFAULT_ENGINE_VERSIONS:
        version = DEFAULT_ENGINE_VERSIONS[engine]
        result.decide(rid, f"engine version not given: {engine} {version}")
    database["engine_version"] = version

    instance_class = props.get("instance_class")
    if instance_class is None:
        instance_class = DEFAULT_INSTANCE_CLASS
        result.decide(rid, f"instance class not given: {instance_class}")
    database["instance_class"] = instance_class

    storage = props.get("allocated_storage_gb")
    if storage is None:
        storage = DEFAULT_STORAGE_GB
        result.decide(rid, f"storage not given: {storage} GiB")
    database["allocated_storage_gb"] = storage
    database["max_allocated_storage_gb"] = storage * STORAGE_GROWTH
    result.decide(rid, f"storage grows automatically up to {storage * STORAGE_GROWTH} GiB")

    multi_az = props.get("multi_az")
    if view.env == "prod" and multi_az is not True:
        multi_az = True
        result.decide(rid, "multi_az turned on: the standard requires it in prod")
    elif multi_az is None:
        multi_az = False
        result.decide(rid, "multi_az not given: single zone (not prod)")
    database["multi_az"] = multi_az

    database["database_name"] = re.sub(r"[^a-zA-Z0-9_]", "_", view.prefix)[:63]
    if props.get("read_replicas"):
        result.problem(
            "warning", rid, "read replicas are not supported by the data-rds module; none created"
        )

    vpc = view.vpc_of(rid)
    subnets = view.subnets(vpc, "private_data") if vpc else []
    if len(subnets) < 2:
        result.problem(
            "blocking",
            rid,
            f"a database needs private_data subnets in at least 2 zones; found {len(subnets)}",
            "engineer",
        )

    sgs = view.attached("security_group", rid)
    if not sgs:
        result.problem("blocking", rid, "no security group is attached to the database")

    keys = view.keys_encrypting(rid)
    if not keys:
        result.problem("blocking", rid, "no KMS key encrypts the database")

    monitoring = [
        r
        for r in view.attached("iam_role", rid)
        if view.props(r).get("assumed_by") == "rds_monitoring"
    ]
    if not monitoring:
        result.problem(
            "blocking", rid, "no IAM role (assumed_by rds_monitoring) for enhanced monitoring"
        )

    logs_key = view.logs_key(rid)
    if logs_key is None:
        result.problem("blocking", rid, "no KMS key for the database's log groups")

    inputs = {
        "database": database,
        "subnet_ids": [ref_subnet_id(view, s) for s in subnets],
        "security_group_ids": [ref_sg_id(view, sg) for sg in sgs],
        "kms_key_arn": ref_kms_arn(view, keys[0]) if keys else None,
        "monitoring_role_arn": ref_role_arn(view, monitoring[0]) if monitoring else None,
        "logs": {"kms_key_arn": ref_kms_arn(view, logs_key) if logs_key else None},
        "tags": view.tags(),
    }
    view.call(result, rid, "data-rds", inputs, [rid])
