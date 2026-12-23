"""The six generation tools (src/tools/generation/).

The main fixture is the three-tier example after review and enrichment
(src/ir/examples/three_tier_web_enriched.json). Its calls are compared with the hand-written
examples of each module (modules/*/examples), which were checked with terraform when the modules
were built.
"""

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from tools.generation import (
    GENERATION_TOOL_SPECS,
    TOOLS,
    GenerationContext,
    GenerationError,
    run_all,
    run_tool,
)
from tools.generation.common import IRView, Ref, iter_refs
from tools.registry import Registry

ROOT = Path(__file__).resolve().parent.parent
BUCKET = "a2i-registry-123456789012-us-east-1"
ACCOUNT = "123456789012"
CERT = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555"
TOPIC = "arn:aws:sns:us-east-1:123456789012:shop-dev-alerts"

_spec = importlib.util.spec_from_file_location(
    "publish_modules", ROOT / "scripts/publish_modules.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["publish_modules"] = pm
_spec.loader.exec_module(pm)


@pytest.fixture(scope="module")
def registry() -> Registry:
    modules = pm.load_modules(ROOT / "modules", BUCKET, "us-east-1")
    index = pm.build_index(modules, None, BUCKET, "us-east-1", "2026-12-23T10:00:00Z")
    return Registry(json.loads(json.dumps(index)))


@pytest.fixture
def ir() -> dict:
    return json.loads((ROOT / "src/ir/examples/three_tier_web_enriched.json").read_text())


def ctx(**kw) -> GenerationContext:
    return GenerationContext(ACCOUNT, **kw)


def run(ir, registry, tool, **kw) -> dict:
    return run_tool(tool, ir, registry=registry, context=ctx(**kw))


def call(result: dict, key: str) -> dict:
    return next(c for c in result["calls"] if c["key"] == key)


def example(module: str, name: str | None = None) -> dict:
    path = next((ROOT / "modules" / module / "examples").glob(f"{name or '*'}/inputs.json"))
    return json.loads(path.read_text())


def resource(ir: dict, rid: str) -> dict:
    return next(r for r in ir["resources"] if r["id"] == rid)


def problems(result: dict, severity: str = "blocking") -> list[str]:
    return [p["message"] for p in result["problems"] if p["severity"] == severity]


# ---- the whole three-tier design ---------------------------------------------------------------


def test_every_tool_succeeds_on_the_three_tier_design(ir, registry):
    out = run_all(
        ir, registry=registry, context=ctx(certificate_arn=CERT, alarm_topic_arns=(TOPIC,))
    )
    assert set(out) == set(TOOLS)
    for name, result in out.items():
        assert result["ok"], (name, result["problems"])
        assert result["problems"] == [], (name, result["problems"])
    keys = [c["key"] for r in out.values() for c in r["calls"]]
    assert sorted(keys) == sorted(
        [
            "vpc_main", "alb_web", "asg_app", "s3_assets", "s3_logs", "rds_main",
            "security-groups-vpc_main", "role_app", "role_rds_monitoring", "kms-keys",
            "observability",
        ]
    )  # fmt: skip


def test_every_reference_points_at_a_real_output_of_a_real_call(ir, registry):
    out = run_all(ir, registry=registry, context=ctx())
    view = IRView(ir, ctx(), registry)
    calls = {c.key: c for tool in TOOLS.values() for c in tool(view).calls}
    assert len(calls) == sum(len(r["calls"]) for r in out.values())  # keys are unique
    for c in calls.values():
        for ref in iter_refs(c.inputs):
            assert ref.call in calls, (c.key, ref)
            target = registry.get(calls[ref.call].module)
            assert ref.output in target.outputs, (c.key, ref)
            if isinstance(ref.key, str):
                # map outputs are keyed by IR id: the key must be one the target call creates
                made = calls[ref.call].ir_resource_ids
                made += list(calls[ref.call].inputs.get("target_groups", {}))
                assert ref.key in made, (c.key, ref)


def test_results_are_deterministic_whatever_the_order_of_the_ir(ir, registry):
    first = run_all(ir, registry=registry, context=ctx())
    shuffled = copy.deepcopy(ir)
    shuffled["resources"].reverse()
    shuffled["links"].reverse()
    assert run_all(shuffled, registry=registry, context=ctx()) == first
    assert run_all(ir, registry=registry, context=ctx()) == first


def test_results_are_plain_json(ir, registry):
    out = run_all(ir, registry=registry, context=ctx())
    assert json.loads(json.dumps(out)) == out


# ---- matches the hand-checked module examples ---------------------------------------------------


def test_network_vpc_call_matches_the_module_example(ir, registry):
    got = call(run(ir, registry, "network"), "vpc_main")["inputs"]
    want = example("network-vpc")
    for part in ("vpc", "subnets", "internet_gateway", "nat_gateways", "route_tables"):
        assert got[part] == want[part], part
    assert got["flow_logs"]["log_group_name"] == want["flow_logs"]["log_group_name"]
    assert got["flow_logs"]["role_name"] == want["flow_logs"]["role_name"]
    assert got["flow_logs"]["kms_key_arn"] == {
        "$ref": {"call": "kms-keys", "output": "key_arns", "key": "kms_logs"}
    }


def test_network_alb_call_matches_the_module_example(ir, registry):
    got = call(run(ir, registry, "network", certificate_arn=CERT), "alb_web")["inputs"]
    want = example("network-alb")
    assert got["load_balancer"]["name"] == want["load_balancer"]["name"]
    assert got["load_balancer"]["scheme"] == "internet-facing"
    assert [r["$ref"]["key"] for r in got["load_balancer"]["subnet_ids"]] == [
        "subnet_public_a",
        "subnet_public_b",
    ]
    assert got["https_listener"]["certificate_arn"] == CERT
    tg, want_tg = got["target_groups"]["asg_app"], want["target_groups"]["asg_app"]
    assert (tg["name"], tg["port"]) == (want_tg["name"], want_tg["port"])
    assert got["default_target_group"] == "asg_app"
    assert got["access_logs"]["prefix"] == want["access_logs"]["prefix"]


def _rules(groups: dict) -> set:
    """Rules as comparable tuples, without descriptions."""
    out = set()
    for sg, g in groups.items():
        for direction in ("ingress", "egress"):
            for r in g.get(direction, []):
                peer = next(v for k, v in r.items() if k.startswith(("from_", "to_")))
                out.add((sg, direction, r["port"], peer, r.get("derived_from_link")))
    return out


def test_security_groups_match_the_module_example(ir, registry):
    got = call(run(ir, registry, "security"), "security-groups-vpc_main")["inputs"]
    want = example("security-sg")
    assert _rules(got["security_groups"]) == _rules(want["security_groups"])
    for sg in ("sg_alb", "sg_app", "sg_db"):
        assert got["security_groups"][sg]["name"] == want["security_groups"][sg]["name"]
    assert got["security_groups"]["sg_alb"]["internet_facing"] is True
    assert got["security_groups"]["sg_app"]["internet_facing"] is False


def test_app_role_matches_the_module_example(ir, registry):
    got = call(run(ir, registry, "security"), "role_app")["inputs"]
    want = example("security-iam-role")
    assert got["role"]["name"] == want["role"]["name"]
    assert got["role"]["cloudwatch_agent"] is True
    assert [b["level"] for b in got["access"]["s3_buckets"]] == ["read_write"]
    assert got["access"]["kms_keys"][0]["via_services"] == ["s3"]
    assert got["access"]["log_groups"] == [
        {"log_group_arn": {"$ref": {"call": "observability", "output": "log_group_arns",
                                    "key": "log_app"}}}
    ]  # fmt: skip


def test_kms_keys_match_the_module_example(ir, registry):
    got = call(run(ir, registry, "security"), "kms-keys")["inputs"]["keys"]
    want = example("security-kms")["keys"]
    for key in ("kms_data", "kms_logs"):
        assert got[key]["alias"] == want[key]["alias"]
        assert got[key]["service_access"] == want[key]["service_access"]


def test_buckets_match_the_module_examples(ir, registry):
    result = run(ir, registry, "storage")
    assets, logs = call(result, "s3_assets")["inputs"], call(result, "s3_logs")["inputs"]
    want_assets, want_logs = example("storage-s3", "assets"), example("storage-s3", "log-bucket")
    assert assets["bucket"] == want_assets["bucket"]
    assert (
        assets["access_logging"]["target_prefix"] == want_assets["access_logging"]["target_prefix"]
    )
    assert logs["bucket"] == want_logs["bucket"]
    assert logs["log_delivery"] == want_logs["log_delivery"]
    assert logs["retention"] == want_logs["retention"]
    assert "kms_key_arn" not in logs  # log delivery needs SSE-S3


def test_database_matches_the_module_example(ir, registry):
    got = call(run(ir, registry, "database"), "rds_main")["inputs"]
    want = example("data-rds")
    assert got["database"] == want["database"]


def test_app_servers_match_the_module_example(ir, registry):
    got = call(run(ir, registry, "compute"), "asg_app")["inputs"]
    want = example("compute-asg")
    assert got["autoscaling_group"] == want["autoscaling_group"]
    assert got["instance"] == want["instance"]
    assert got["instance_profile_name"] == {
        "$ref": {"call": "role_app", "output": "instance_profile_name"}
    }
    assert got["target_group_arns"] == [
        {"$ref": {"call": "alb_web", "output": "target_group_arns", "key": "asg_app"}}
    ]


def test_observability_matches_the_module_example(ir, registry):
    got = call(run(ir, registry, "observability"), "observability")["inputs"]
    want = example("obs-cloudwatch")
    assert got["log_groups"] == want["log_groups"]
    for alarm, spec in want["alarms"].items():
        mine = got["alarms"][alarm]
        assert (mine["name"], mine["metric"], mine["threshold"], mine["target"]["type"]) == (
            spec["name"], spec["metric"], spec["threshold"], spec["target"]["type"]
        )  # fmt: skip


# ---- decisions where the IR is silent -----------------------------------------------------------


def test_missing_certificate_becomes_a_terraform_variable(ir, registry):
    result = run(ir, registry, "network")
    assert result["ok"]
    cert = call(result, "alb_web")["inputs"]["https_listener"]["certificate_arn"]
    assert cert["$var"]["name"] == "certificate_arn"
    assert any("var.certificate_arn" in m for m in problems(result, "warning"))


def test_defaults_are_reported_as_decisions(ir, registry):
    props = resource(ir, "asg_app")["properties"]
    del props["instance_type"], props["desired_capacity"]
    props["os"] = "unknown"
    result = run(ir, registry, "compute")
    assert result["ok"]
    decided = " | ".join(d["decision"] for d in result["decisions"])
    assert "instance_type not given: t3.micro" in decided
    assert "operating system not given: amazon-linux-2023" in decided
    assert "desired_capacity not given" in decided
    assert call(result, "asg_app")["inputs"]["instance"] == {
        "instance_type": "t3.micro",
        "os": "amazon-linux-2023",
    }


def test_prod_database_is_made_multi_az(ir, registry):
    ir["deployment"]["environment"] = "prod"
    resource(ir, "rds_main")["properties"]["multi_az"] = False
    result = run(ir, registry, "database")
    assert result["ok"], result["problems"]
    assert call(result, "rds_main")["inputs"]["database"]["multi_az"] is True
    assert any("required in prod" in d["decision"] or "requires it in prod" in d["decision"]
               for d in result["decisions"])  # fmt: skip


def test_one_nat_gateway_serves_both_zones_with_a_decision(ir, registry):
    ir["resources"] = [r for r in ir["resources"] if r["id"] != "nat_b"]
    result = run(ir, registry, "network")
    assert result["ok"]
    tables = call(result, "vpc_main")["inputs"]["route_tables"]
    assert tables["app_a"]["nat_gateway"] == tables["app_b"]["nat_gateway"] == "nat_a"
    assert any("another zone" in d["decision"] for d in result["decisions"])


def test_link_without_port_uses_the_protocol_port(ir, registry):
    link = next(lnk for lnk in ir["links"] if lnk["id"] == "l_app_db")
    del link["port"]
    result = run(ir, registry, "security")
    sg_db = call(result, "security-groups-vpc_main")["inputs"]["security_groups"]["sg_db"]
    assert sg_db["ingress"][0]["port"] == 5432
    assert any(d["resource"] == "l_app_db" for d in result["decisions"])


def test_flow_log_role_is_left_to_the_vpc_module(ir, registry):
    ir["resources"].append({
        "id": "role_flow", "type": "iam_role", "label": "Flow logs role", "origin": "inferred",
        "confidence": 0.9, "rationale": "VPC flow logs",
        "properties": {"assumed_by": "vpc_flow_logs"},
    })  # fmt: skip
    result = run(ir, registry, "security")
    assert result["ok"]
    assert "role_flow" not in [c["key"] for c in result["calls"]]


# ---- problems -----------------------------------------------------------------------------------


def unencrypt(ir: dict, key: str, rid: str) -> None:
    resource(ir, key)["properties"]["encrypts"].remove(rid)


@pytest.mark.parametrize(
    ("tool", "change", "message"),
    [
        ("database", lambda ir: unencrypt(ir, "kms_data", "rds_main"),
         "no KMS key encrypts the database"),
        ("database", lambda ir: resource(ir, "rds_main")["properties"].update(engine="unknown"),
         "engine is not known"),
        ("database", lambda ir: resource(ir, "role_rds_monitoring")["properties"].update(
            attached_to=[]), "enhanced monitoring"),
        ("compute", lambda ir: resource(ir, "sg_app")["properties"].update(attached_to=[]),
         "no security group is attached to the servers"),
        ("compute", lambda ir: resource(ir, "role_app")["properties"].update(attached_to=[]),
         "no IAM role"),
        ("storage", lambda ir: unencrypt(ir, "kms_data", "s3_assets"),
         "no KMS key encrypts the bucket"),
        ("network", lambda ir: resource(ir, "kms_logs")["properties"].update(encrypts=[]),
         "no KMS key for the VPC flow logs"),
        ("network", lambda ir: resource(ir, "s3_logs")["properties"].update(purpose="backups"),
         "no logs bucket"),
        ("observability", lambda ir: resource(ir, "alarm_app_unhealthy")["properties"].update(
            target="rds_main"), "HealthyHostCount"),
        ("observability", lambda ir: resource(ir, "kms_logs")["properties"].update(
            encrypts=["vpc_main"]), "no KMS key encrypts the log groups"),
    ],
)  # fmt: skip
def test_blocking_problems_are_explained(ir, registry, tool, change, message):
    change(ir)
    result = run(ir, registry, tool)
    assert not result["ok"]
    assert any(message in m for m in problems(result)), result["problems"]


def test_alb_with_one_public_subnet_is_blocked(ir, registry):
    ir["resources"] = [r for r in ir["resources"] if r["id"] not in ("subnet_public_b", "nat_b")]
    result = run(ir, registry, "network")
    assert any("at least 2 zones" in m for m in problems(result))


def test_internet_ingress_from_a_non_internet_actor_needs_a_cidr(ir, registry):
    resource(ir, "users")["properties"]["kind"] = "on_premises"
    rule = resource(ir, "sg_alb")["properties"]["ingress"][0]
    del rule["from_cidr"]
    rule["from_resource"] = "users"
    result = run(ir, registry, "security")
    assert any("give its CIDR range" in m for m in problems(result))


def test_contract_violations_are_reported_with_their_path(ir, registry):
    # A Windows server can't run on a Graviton (arm64) instance type: the module refuses it.
    props = resource(ir, "asg_app")["properties"]
    props.update(os="windows", instance_type="t4g.medium")
    result = run(ir, registry, "compute")
    assert not result["ok"]
    assert any(m.startswith("compute-asg input instance.instance_type") for m in problems(result))


def test_module_versions_can_be_pinned(ir, registry):
    pinned = run(ir, registry, "security", module_versions={"security-kms": "1.1.0"})
    assert call(pinned, "kms-keys")["version"] == "1.1.0"
    missing = run(ir, registry, "security", module_versions={"security-kms": "9.9.9"})
    assert not missing["ok"]


# ---- what the tools refuse ----------------------------------------------------------------------


def test_only_an_enriched_ir_is_accepted(registry):
    extracted = json.loads((ROOT / "src/ir/examples/three_tier_web.json").read_text())
    with pytest.raises(GenerationError, match="enriched"):
        run(extracted, registry, "network")


def test_an_invalid_ir_is_refused(ir, registry):
    resource(ir, "subnet_app_b")["properties"]["cidr"] = "10.9.0.0/24"  # outside the VPC
    with pytest.raises(GenerationError, match="not valid"):
        run(ir, registry, "network")


def test_unknown_tool_and_bad_account(ir, registry):
    with pytest.raises(GenerationError, match="unknown generation tool"):
        run(ir, registry, "lambda")
    with pytest.raises(GenerationError, match="12 digits"):
        GenerationContext("1234")


def test_tool_specs_name_every_tool():
    assert [s["name"] for s in GENERATION_TOOL_SPECS] == [f"generate_{t}" for t in TOOLS]
    for spec in GENERATION_TOOL_SPECS:
        assert spec["input_schema"]["properties"] == {}


def test_ref_samples_are_distinct_per_resource(ir, registry):
    view = IRView(ir, ctx(), registry)
    refs = [r for c in TOOLS["compute"](view).calls for r in iter_refs(c.inputs)]
    assert all(isinstance(r, Ref) for r in refs)
    subnet_samples = [r.sample for r in refs if r.output == "subnet_ids"]
    assert len(set(subnet_samples)) == len(subnet_samples) == 2
