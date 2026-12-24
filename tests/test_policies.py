"""The OPA policy library (policies/) and its Python side (src/tools/policies.py).

tests/fixtures/plan_three_tier.json is a real `terraform show -json` plan of the Terraform the
agents generated for the three-tier example (step 5b), trimmed to resource_changes and
configuration, with the account id replaced by 123456789012. Every policy passes on it; each
test below breaks one thing and checks that the right policy reports the right resource.
"""

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from ir import load_schema
from tools.policies import PolicyError, PolicyLibrary, _parse, evaluate

ROOT = Path(__file__).resolve().parent.parent
PLAN = json.loads((ROOT / "tests/fixtures/plan_three_tier.json").read_text())
HAS_OPA = shutil.which("opa") is not None
needs_opa = pytest.mark.skipif(not HAS_OPA, reason="opa is not installed")


@pytest.fixture
def plan() -> dict:
    return copy.deepcopy(PLAN)


def change(plan: dict, address: str) -> dict:
    return next(r for r in plan["resource_changes"] if r["address"] == address)["change"]


def drop(plan: dict, address: str) -> None:
    plan["resource_changes"] = [r for r in plan["resource_changes"] if r["address"] != address]


def found(result: dict, kind: str = "violations") -> set[tuple[str, str]]:
    return {(v["policy"], v["resource"]) for v in result[kind]}


DB = "module.rds_main.aws_db_instance.this"
LT = "module.asg_app.aws_launch_template.this"
FLOW = "module.vpc_main.aws_flow_log.this"
ASSETS_SSE = "module.s3_assets.aws_s3_bucket_server_side_encryption_configuration.this"


# ---- the library --------------------------------------------------------------------------------


def test_the_starter_library_has_fifteen_policies():
    library = PolicyLibrary.load()
    assert [p.id for p in library] == [
        "ALB-001", "EC2-001", "EC2-002", "EC2-003", "LOG-001", "NET-001", "NET-002",
        "RDS-001", "RDS-002", "RDS-003", "RDS-004", "S3-001", "S3-002", "S3-003", "TAG-001",
    ]  # fmt: skip


def test_policy_ir_types_are_real_ir_types():
    types = set(load_schema()["$defs"]["resource"]["properties"]["type"]["enum"])
    for policy in PolicyLibrary.load():
        assert set(policy.ir_types) <= types, policy.id
        assert policy.ir_types or policy.applies_to_all, policy.id


def test_list_and_read_policy_tools():
    library = PolicyLibrary.load()
    listed = library.list_policies()["policies"]
    assert {"id": "RDS-001", "title": "Databases are never publicly accessible",
            "severity": "critical", "ir_types": ["rds_instance"], "applies_to_all": False,
            "satisfied_by": "module"} in listed  # fmt: skip
    details = library.read_policy("RDS-001")
    assert "package a2i.policies.rds_001" in details["rego"]
    assert details["terraform_types"] == ["aws_db_instance"]
    assert "data-rds always sets publicly_accessible = false" in details["remediation"]
    with pytest.raises(PolicyError, match="no policy 'XYZ-001'"):
        library.read_policy("XYZ-001")


def test_applies_to():
    library = PolicyLibrary.load()
    assert library.applies_to(library.get("RDS-001"), "rds_instance")
    assert not library.applies_to(library.get("RDS-001"), "s3_bucket")
    assert library.applies_to(library.get("TAG-001"), "s3_bucket")  # every resource


def test_versions_are_file_hashes():
    versions = PolicyLibrary.load().versions()
    assert len(versions) == 15
    assert all(len(sha) == 64 for sha in versions.values())


def header(pid: str, severity: str, package: str) -> str:
    return (
        f"# METADATA\n# title: T\n# description: D\n# custom:\n#   id: {pid}\n"
        f"#   severity: {severity}\n#   satisfied_by: module\n#   remediation: R\n"
        f"package {package}\n"
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (header("bad", "high", "a2i.policies.bad"), "not like"),
        (header("ABC-001", "huge", "a2i.policies.abc_001"), "severity"),
        (header("ABC-001", "high", "a2i.policies.other"), "package must"),
        ("package a2i.policies.abc_001\n", "no '# METADATA' header"),
    ],
)
def test_bad_policy_headers_are_refused(tmp_path, text, message):
    path = tmp_path / "abc_001.rego"
    path.write_text(text)
    with pytest.raises(PolicyError, match=message):
        _parse(path)


def test_duplicate_policy_ids_are_refused(tmp_path):
    source = (ROOT / "policies/rds_001_not_public.rego").read_text()
    (tmp_path / "a.rego").write_text(source)
    (tmp_path / "b.rego").write_text(source)
    with pytest.raises(PolicyError, match="defined twice"):
        PolicyLibrary.load(tmp_path)


@needs_opa
def test_policies_compile_strictly_and_are_formatted():
    check = subprocess.run(["opa", "check", "--strict", str(ROOT / "policies")],  # noqa: S603, S607
                           capture_output=True, text=True, check=False)  # fmt: skip
    assert check.returncode == 0, check.stderr
    fmt = subprocess.run(["opa", "fmt", "--list", str(ROOT / "policies")],  # noqa: S603, S607
                         capture_output=True, text=True, check=False)  # fmt: skip
    assert fmt.stdout.strip() == "", f"run `opa fmt -w policies/`: {fmt.stdout}"


# ---- the real plan passes ------------------------------------------------------------------------


@needs_opa
def test_the_generated_three_tier_plan_passes_every_policy(plan):
    assert evaluate(plan) == {"passed": True, "violations": [], "warnings": []}


# ---- each policy catches what it is for ----------------------------------------------------------


def make_prod(plan: dict) -> None:
    change(plan, DB)["after"]["tags_all"]["Environment"] = "prod"


def set_ingress_port(plan: dict, port: int) -> None:
    rule = change(plan, 'module.security-groups-vpc_main.aws_vpc_security_group_ingress_rule'
                        '.this["sg_alb/tcp/443/0.0.0.0/0"]')["after"]  # fmt: skip
    rule["from_port"] = rule["to_port"] = port


def remove_tls_statement(plan: dict) -> None:
    call = plan["configuration"]["root_module"]["module_calls"]["s3_assets"]["module"]
    for resource in call["resources"]:
        if resource["type"] == "aws_iam_policy_document":
            resource["expressions"]["statement"] = [
                s
                for s in resource["expressions"]["statement"]
                if s.get("sid", {}).get("constant_value") != "DenyInsecureTransport"
            ]


def sse_s3_on_assets(plan: dict) -> None:
    sse = change(plan, ASSETS_SSE)
    sse["after"]["rule"][0]["apply_server_side_encryption_by_default"] = [
        {"sse_algorithm": "AES256"}
    ]
    sse["after_unknown"]["rule"][0]["apply_server_side_encryption_by_default"] = [{}]


def no_kms(plan: dict, address: str) -> None:
    c = change(plan, address)
    c["after"]["kms_key_id"] = None
    c["after_unknown"]["kms_key_id"] = False


BREAKS = [
    ("S3-001", "module.s3_assets.aws_s3_bucket_public_access_block.this",
     lambda p: change(p, "module.s3_assets.aws_s3_bucket_public_access_block.this")["after"]
     .update(block_public_policy=False)),
    ("S3-001", "module.s3_assets.aws_s3_bucket.this",
     lambda p: drop(p, "module.s3_assets.aws_s3_bucket_public_access_block.this")),
    ("S3-002", ASSETS_SSE, sse_s3_on_assets),
    ("S3-002", "module.s3_logs.aws_s3_bucket.this",
     lambda p: drop(p, "module.s3_logs.aws_s3_bucket_server_side_encryption_configuration.this")),
    ("S3-003", "module.s3_assets.aws_s3_bucket.this",
     lambda p: drop(p, "module.s3_assets.aws_s3_bucket_policy.this")),
    ("S3-003", "module.s3_assets.aws_s3_bucket.this", remove_tls_statement),
    ("RDS-001", DB, lambda p: change(p, DB)["after"].update(publicly_accessible=True)),
    ("RDS-002", DB, lambda p: change(p, DB)["after"].update(storage_encrypted=False)),
    ("RDS-002", DB, lambda p: no_kms(p, DB)),
    ("RDS-003", DB, lambda p: change(p, DB)["after"].update(backup_retention_period=3)),
    ("RDS-003", DB, lambda p: (make_prod(p),
                               change(p, DB)["after"].update(deletion_protection=False))),
    ("RDS-004", DB, lambda p: (make_prod(p), change(p, DB)["after"].update(multi_az=False))),
    ("EC2-001", LT, lambda p: change(p, LT)["after"]["metadata_options"][0]
     .update(http_tokens="optional")),
    ("EC2-002", LT, lambda p: change(p, LT)["after"]["network_interfaces"][0]
     .update(associate_public_ip_address="true")),
    ("EC2-002", 'module.vpc_main.aws_subnet.this["subnet_public_a"]',
     lambda p: change(p, 'module.vpc_main.aws_subnet.this["subnet_public_a"]')["after"]
     .update(map_public_ip_on_launch=True)),
    ("EC2-003", LT, lambda p: change(p, LT)["after"]["block_device_mappings"][0]["ebs"][0]
     .update(encrypted="false")),
    ("NET-001", 'module.security-groups-vpc_main.aws_vpc_security_group_ingress_rule'
                '.this["sg_alb/tcp/443/0.0.0.0/0"]', lambda p: set_ingress_port(p, 22)),
    ("NET-002", "module.vpc_main.aws_vpc.this", lambda p: drop(p, FLOW)),
    ("NET-002", FLOW, lambda p: change(p, FLOW)["after"].update(traffic_type="REJECT")),
    ("ALB-001", "module.alb_web.aws_lb_listener.https",
     lambda p: change(p, "module.alb_web.aws_lb_listener.https")["after"]
     .update(ssl_policy="ELBSecurityPolicy-2016-08")),
    ("ALB-001", "module.alb_web.aws_lb_listener.http_redirect[0]",
     lambda p: change(p, "module.alb_web.aws_lb_listener.http_redirect[0]")["after"]
     ["default_action"][0].update(type="forward", redirect=[])),
    ("LOG-001", 'module.observability.aws_cloudwatch_log_group.this["log_app"]',
     lambda p: no_kms(p, 'module.observability.aws_cloudwatch_log_group.this["log_app"]')),
    ("LOG-001", 'module.observability.aws_cloudwatch_log_group.this["log_app"]',
     lambda p: change(p, 'module.observability.aws_cloudwatch_log_group.this["log_app"]')["after"]
     .update(retention_in_days=0)),
    ("LOG-001", 'module.observability.aws_cloudwatch_log_group.this["log_app"]',
     lambda p: change(p, 'module.observability.aws_cloudwatch_log_group.this["log_app"]')["after"]
     .update(retention_in_days=30)),
    ("TAG-001", "module.vpc_main.aws_vpc.this",
     lambda p: change(p, "module.vpc_main.aws_vpc.this")["after"]["tags_all"].pop("Owner")),
]  # fmt: skip


@needs_opa
@pytest.mark.parametrize(("policy", "resource", "breaker"), BREAKS,
                         ids=[f"{p}-{i}" for i, (p, _, _) in enumerate(BREAKS)])  # fmt: skip
def test_each_policy_catches_its_violation(plan, policy, resource, breaker):
    breaker(plan)
    result = evaluate(plan)
    assert result["passed"] is False
    assert found(result) == {(policy, resource)}, result["violations"]


@needs_opa
def test_every_policy_is_exercised_by_a_break():
    assert {p for p, _, _ in BREAKS} == {p.id for p in PolicyLibrary.load()}


@needs_opa
def test_internet_ingress_from_a_classic_rule_is_caught(plan):
    plan["resource_changes"].append({
        "address": "aws_security_group_rule.rdp", "mode": "managed",
        "type": "aws_security_group_rule", "name": "rdp",
        "change": {"actions": ["create"], "after": {
            "type": "ingress", "protocol": "tcp", "from_port": 3389, "to_port": 3389,
            "cidr_blocks": ["0.0.0.0/0"], "ipv6_cidr_blocks": None}, "after_unknown": {}},
    })  # fmt: skip
    result = evaluate(plan)
    assert found(result) == {("NET-001", "aws_security_group_rule.rdp")}
    assert "tcp 3389-3389" in result["violations"][0]["message"]


# ---- warnings: what can't be checked at plan time ------------------------------------------------


@needs_opa
def test_deletion_protection_off_outside_prod_is_a_warning(plan):
    change(plan, DB)["after"]["deletion_protection"] = False
    result = evaluate(plan)
    assert result["passed"] is True
    assert found(result, "warnings") == {("RDS-003", DB)}


@needs_opa
def test_unverifiable_bucket_encryption_is_a_warning(plan):
    change(plan, ASSETS_SSE)["after_unknown"]["rule"][0]["apply_server_side_encryption_by_default"][
        0
    ]["kms_master_key_id"] = False
    result = evaluate(plan)
    assert result["passed"] is True
    assert found(result, "warnings") == {("S3-002", ASSETS_SSE)}


@needs_opa
def test_violations_are_sorted_and_stable(plan):
    change(plan, DB)["after"].update(publicly_accessible=True, storage_encrypted=False)
    set_ingress_port(plan, 22)
    first, second = evaluate(plan), evaluate(copy.deepcopy(plan))
    assert first == second
    assert [v["policy"] for v in first["violations"]] == ["NET-001", "RDS-001", "RDS-002"]


def test_evaluate_needs_opa():
    with pytest.raises(PolicyError, match="opa is not installed"):
        evaluate(PLAN, opa="/no/such/opa")
