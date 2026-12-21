"""Tests for the naming convention (config/naming.yaml, src/tools/naming.py; DESIGN.md §16)."""

import json

import pytest

from ir import SCHEMA_PATH
from tools.naming import NamingError, load

N = load()
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
DEPLOYMENT = {
    "region": "us-east-1",
    "environment": "dev",
    "name_prefix": "shop",
    "owner": "platform-team",
    "tags": {"CostCenter": "1234", "Team": "web"},
}


def name(ir_type: str, ir_id: str, **kw) -> str:
    return N.name(ir_type, ir_id, prefix=kw.pop("prefix", "shop"), env=kw.pop("env", "dev"), **kw)


# ---- DESIGN.md §16.1 examples ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ir_type", "ir_id", "expected"),
    [
        ("vpc", "vpc_main", "shop-dev-main-vpc"),
        ("subnet", "subnet_public_a", "shop-dev-public-a-snet"),
        ("subnet", "subnet_app_a", "shop-dev-app-a-snet"),
        ("internet_gateway", "igw", "shop-dev-igw"),
        ("nat_gateway", "nat_a", "shop-dev-a-nat"),
        ("alb", "alb_web", "shop-dev-web-alb"),
        ("autoscaling_group", "asg_app", "shop-dev-app-asg"),
        ("rds_instance", "rds_main", "shop-dev-main-rds"),
        ("ec2_instance", "ec2_bastion", "shop-dev-bastion-ec2"),
    ],
)
def test_design_examples(ir_type, ir_id, expected):
    assert name(ir_type, ir_id) == expected
    assert N.check_name(ir_type, expected) == []


def test_component_override_for_implied_resources():
    assert name("launch_template", "asg_app", component="app") == "shop-dev-app-lt"
    assert name("security_group", "x", component="app") == "shop-dev-app-sg"
    assert name("iam_role", "x", component="app") == "shop-dev-app-role"
    assert name("route_table", "x", component="public") == "shop-dev-public-rt"


def test_component_ignores_resource_count():
    # The same id always gives the same name, however many VPCs the IR has.
    assert N.component("vpc", "vpc_main") == "main"
    assert N.component("vpc", "vpc") == ""
    assert N.component("subnet", "subnet__public__a") == "public-a"


# ---- exceptions --------------------------------------------------------------------------------


def test_s3_bucket_includes_account_and_region():
    assert (
        name("s3_bucket", "s3_assets", account_id="123456789012", region="us-east-1")
        == "shop-dev-assets-123456789012-us-east-1"
    )
    with pytest.raises(NamingError, match="account_id"):
        name("s3_bucket", "s3_assets", region="us-east-1")


def test_kms_alias_and_log_group_paths():
    assert name("kms_key", "kms_data") == "alias/shop-dev-data"
    assert name("cloudwatch_log_group", "log_app") == "/shop/dev/app"
    assert name("cloudwatch_log_group", "x", component="main-vpc-flow") == "/shop/dev/main-vpc-flow"
    assert name("kms_key", "kms") == "alias/shop-dev"


# ---- length limits -----------------------------------------------------------------------------


def test_long_names_are_shortened_with_a_hash():
    long_id = "alb_customer_facing_checkout"
    result = name("alb", long_id, env="prod")
    assert len(result) <= 32
    assert result.startswith("shop-prod-customer")
    assert result.endswith("-alb")
    assert N.check_name("alb", result) == []
    # Deterministic, and two long ids with the same start still differ.
    assert name("alb", long_id, env="prod") == result
    assert name("alb", "alb_customer_facing_checkout_eu", env="prod") != result


def test_names_within_the_limit_are_unchanged():
    assert name("alb", "alb_web", env="prod") == "shop-prod-web-alb"


def test_check_name_reports_problems():
    assert N.check_name("vpc", "Shop-dev-main-vpc")
    assert N.check_name("vpc", "shop-dev-main-snet")
    assert N.check_name("alb", "shop-dev-" + "x" * 30 + "-alb")


# ---- bad inputs --------------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["s", "Shop", "shop-", "a-very-long-prefix", "1shop"])
def test_bad_prefix(prefix):
    with pytest.raises(NamingError, match="prefix"):
        name("vpc", "vpc_main", prefix=prefix)


def test_bad_environment_and_type():
    with pytest.raises(NamingError, match="environment"):
        name("vpc", "vpc_main", env="staging")
    with pytest.raises(NamingError, match="no naming rule"):
        name("lambda_function", "fn")


def test_bad_component_override():
    with pytest.raises(NamingError, match="component"):
        name("vpc", "x", component="Main_VPC")


# ---- tags --------------------------------------------------------------------------------------


def test_mandatory_tags():
    tags = N.tags(
        name="shop-dev-main-vpc", deployment=DEPLOYMENT, job_id="job123", resource_id="vpc_main"
    )
    assert tags == {
        "Name": "shop-dev-main-vpc",
        "Application": "shop",
        "Environment": "dev",
        "Owner": "platform-team",
        "CostCenter": "1234",
        "ManagedBy": "terraform",
        "GeneratedBy": "arch-to-infra-engine",
        "A2IJobId": "job123",
        "A2IResourceId": "vpc_main",
        "Team": "web",
    }


def test_tags_cannot_be_overridden_or_missing():
    bad = {**DEPLOYMENT, "tags": {"CostCenter": "1", "ManagedBy": "me"}}
    with pytest.raises(NamingError, match="ManagedBy"):
        N.tags(name="n", deployment=bad, job_id="j", resource_id="r")
    bad = {**DEPLOYMENT, "tags": {"Team": "web"}}
    with pytest.raises(NamingError, match="CostCenter"):
        N.tags(name="n", deployment=bad, job_id="j", resource_id="r")


# ---- the config agrees with the IR schema ------------------------------------------------------


def test_config_matches_ir_schema():
    deployment = SCHEMA["$defs"]["deployment"]["properties"]
    assert N.config["environments"] == deployment["environment"]["enum"]
    assert N.config["prefix"]["regex"] == deployment["name_prefix"]["pattern"]
    assert N.config["prefix"]["max_length"] == deployment["name_prefix"]["maxLength"]

    # Every buildable IR type has a naming rule.
    ir_types = set(SCHEMA["$defs"]["resource"]["properties"]["type"]["enum"])
    assert ir_types - {"external_actor", "unknown"} <= set(N.config["types"])

    # The tags the schema forbids in deployment.tags are exactly the ones the engine sets.
    forbidden = deployment["tags"]["propertyNames"]["not"]["anyOf"][0]["enum"]
    assert set(forbidden) == set(N.config["mandatory_tags"]) - {"CostCenter"}


def test_type_codes_are_unique():
    codes = [t["code"] for t in N.config["types"].values()]
    assert len(codes) == len(set(codes))
