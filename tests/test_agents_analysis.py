"""Agents 1 and 2: Architecture Analysis (src/agents/architecture.py) and Requirements &
Dependency (src/agents/requirements.py), driven by a scripted model (no AWS, no cost)."""

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from agents.architecture import OUTPUT_KEY, SCHEMA, run_architecture
from agents.artifacts import LocalArtifactStore
from agents.base import AgentError
from agents.requirements import (
    DEPENDENCIES_KEY,
    ENRICHED_KEY,
    _where,
    answer_schema,
    assess,
    run_requirements,
)
from agents.testing import ScriptedModel, text, use
from ir.validate import check_ir
from tools.generation import GenerationContext, run_all
from tools.registry import Registry

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "src/ir/examples"
BUCKET = "a2i-registry-123456789012-us-east-1"
CONTEXT = GenerationContext("123456789012")

_spec = importlib.util.spec_from_file_location(
    "publish_modules", ROOT / "scripts/publish_modules.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["publish_modules"] = pm
_spec.loader.exec_module(pm)


@pytest.fixture(scope="module")
def registry() -> Registry:
    modules = pm.load_modules(ROOT / "modules", BUCKET, "us-east-1")
    index = pm.build_index(modules, None, BUCKET, "us-east-1", "2026-12-24T10:00:00Z")
    return Registry(json.loads(json.dumps(index)))


@pytest.fixture
def reviewed() -> dict:
    return json.loads((EXAMPLES / "three_tier_web_reviewed.json").read_text())


@pytest.fixture
def enriched_by_hand() -> dict:
    return json.loads((EXAMPLES / "three_tier_web_enriched.json").read_text())


@pytest.fixture
def additions(enriched_by_hand) -> list[dict]:
    """The 14 resources added by hand: what a good agent 2 answer looks like."""
    return [r for r in enriched_by_hand["resources"] if r["origin"] == "inferred"]


@pytest.fixture
def store(tmp_path, reviewed) -> LocalArtifactStore:
    store = LocalArtifactStore(tmp_path, reviewed["job_id"])
    store.write_json("ir/reviewed.json", reviewed)
    return store


def resource(items: list[dict], rid: str) -> dict:
    return next(r for r in items if r["id"] == rid)


# ---- the reviewed example -----------------------------------------------------------------------


def test_reviewed_example_is_the_enriched_one_without_inferred_resources(
    reviewed, enriched_by_hand
):
    assert reviewed["stage"] == "reviewed"
    check_ir(reviewed)
    hand = {r["id"] for r in enriched_by_hand["resources"] if r["origin"] != "inferred"}
    assert {r["id"] for r in reviewed["resources"]} == hand
    assert all(r["origin"] != "inferred" for r in reviewed["resources"])


# ---- agent 1: architecture analysis -------------------------------------------------------------

ANALYSIS = {
    "pattern": "three_tier_web",
    "summary": "Users reach a public load balancer, which forwards to app servers in private "
    "subnets; the app servers use a PostgreSQL database and an assets bucket.",
    "tiers": [
        {"name": "Users", "role": "external", "resource_ids": ["users"]},
        {"name": "Network", "role": "network", "resource_ids": [
            "vpc_main", "igw", "subnet_public_a", "subnet_public_b", "subnet_app_a",
            "subnet_app_b", "subnet_data_a", "subnet_data_b", "nat_a"]},
        {"name": "Web", "role": "web", "resource_ids": ["alb_web"]},
        {"name": "App", "role": "app", "resource_ids": ["asg_app"]},
        {"name": "Data", "role": "data", "resource_ids": ["rds_main", "s3_assets"]},
    ],
    "flows": [
        {"name": "User requests", "kind": "request", "path": ["users", "alb_web", "asg_app"],
         "link_ids": ["l_users_alb", "l_alb_app"], "protocol": "https", "port": 443,
         "description": "HTTPS from users to the load balancer, then to the app servers."},
    ],
    "trust_boundaries": [
        {"name": "Internet to VPC", "description": "Public traffic enters at the load balancer.",
         "inside": ["alb_web"], "crossing_link_ids": ["l_users_alb"]},
    ],
    "assumptions": [{"text": "The app servers serve the whole site.", "about": ["asg_app"]}],
    "concerns": [],
}  # fmt: skip


def test_architecture_analysis_is_written_with_its_run_record(store):
    model = ScriptedModel([[text("Analysed."), use("submit_analysis", ANALYSIS)]])
    run = run_architecture(store, model=model)
    assert run.ok
    assert store.read_json(OUTPUT_KEY) == ANALYSIS
    assert store.read_json("runs/architecture-1.json")["output"] == ANALYSIS
    prompt = model.requests[0]["messages"][0]["content"][0]["text"]
    assert "<reviewed_ir>" in prompt
    assert '"job_id": "job-01example0001"' in prompt
    assert model.requests[0]["tool_names"] == ["submit_analysis"]  # no other tools


def test_architecture_ids_and_coverage_are_checked(store):
    bad = copy.deepcopy(ANALYSIS)
    bad["tiers"][4]["resource_ids"] = [
        "rds_main",
        "redis_cache",
    ]  # s3_assets missing, cache made up
    bad["flows"][0]["link_ids"] = ["l_nope"]
    bad["pattern"] = "other"
    model = ScriptedModel([[use("submit_analysis", bad)], [use("submit_analysis", ANALYSIS)]])
    run = run_architecture(store, model=model)
    problems = model.requests[1]["tool_results"][0]["content"]["problems"]
    assert "tiers/4: 'redis_cache' is not a resource id in the IR" in problems
    assert "flows/0/link_ids: 'l_nope' is not a link id in the IR" in problems
    assert "tiers: these resources are in no tier: s3_assets" in problems
    assert "pattern_detail: describe the pattern when it is 'other'" in problems
    assert run.ok


def test_architecture_needs_a_reviewed_ir(tmp_path, reviewed):
    store = LocalArtifactStore(tmp_path, reviewed["job_id"])
    store.write_json("ir/reviewed.json", {**reviewed, "stage": "extracted"})
    with pytest.raises(ValueError, match="not 'reviewed'"):
        run_architecture(store, model=ScriptedModel([]))


def test_failed_architecture_run_is_recorded_and_writes_nothing(store):
    with pytest.raises(AgentError):
        run_architecture(store, model=ScriptedModel([[text("Done.")], [text("Done.")]]))
    assert not store.exists(OUTPUT_KEY)
    assert store.read_json("runs/architecture-1.json")["ok"] is False


def test_analysis_schema_accepts_the_example():
    from jsonschema import Draft202012Validator

    assert list(Draft202012Validator(SCHEMA).iter_errors(ANALYSIS)) == []


# ---- agent 2: assess (the code that decides) ----------------------------------------------------


def answer(additions, **extra) -> dict:
    return {"resources": copy.deepcopy(additions), "notes": ["One NAT gateway per zone."], **extra}


def test_hand_written_additions_are_accepted(reviewed, additions, registry):
    result = assess(reviewed, answer(additions), registry=registry, context=CONTEXT)
    assert result.ok, result.problems
    assert result.enriched["stage"] == "enriched"
    assert len(result.enriched["resources"]) == 28
    check_ir(result.enriched)
    deps = result.dependencies
    assert deps["resource_modules"]["rds_main"] == {
        "call": "rds_main", "module": "data-rds", "version": "1.0.0"
    }  # fmt: skip
    assert deps["resource_modules"]["sg_db"]["call"] == "security-groups-vpc_main"
    assert deps["build_order"].index("kms-keys") < deps["build_order"].index("rds_main")
    assert "certificate_arn" in deps["variables"]
    assert any("no certificate given" in w for w in result.warnings)


def test_missing_database_key_is_a_problem(reviewed, additions, registry):
    resource(additions, "kms_data")["properties"]["encrypts"] = ["s3_assets", "asg_app"]
    result = assess(reviewed, answer(additions), registry=registry, context=CONTEXT)
    assert not result.ok
    assert "generate_database: rds_main: no KMS key encrypts the database" in result.problems
    assert result.enriched is None


def test_missing_security_groups_are_problems(reviewed, additions, registry):
    kept = [r for r in additions if r["type"] != "security_group"]
    result = assess(reviewed, answer(kept), registry=registry, context=CONTEXT)
    assert any("no security group is attached to the servers" in p for p in result.problems)


def test_ir_errors_point_at_the_proposal(reviewed, additions, registry):
    resource(additions, "sg_app")["properties"]["attached_to"] = ["asg_missing"]
    result = assess(reviewed, answer(additions), registry=registry, context=CONTEXT)
    n = [r["id"] for r in additions].index("sg_app")
    expected = f"resources[{n}] (sg_app)/properties/attached_to/0: [unknown_reference]"
    assert any(p.startswith(expected) for p in result.problems), result.problems


def test_existing_ids_cannot_be_reused(reviewed, additions, registry):
    clash = {**copy.deepcopy(resource(additions, "s3_logs")), "id": "s3_assets"}
    result = assess(reviewed, answer([*additions, clash]), registry=registry, context=CONTEXT)
    assert any("duplicate_id" in p for p in result.problems)


def test_only_logs_buckets_may_be_inferred(reviewed, additions, registry):
    extra = {**copy.deepcopy(resource(additions, "s3_logs")), "id": "s3_backups",
             "properties": {"purpose": "backups"}}  # fmt: skip
    result = assess(reviewed, answer([*additions, extra]), registry=registry, context=CONTEXT)
    assert any("only a logs bucket" in p and "s3_backups" in p for p in result.problems)


def test_regional_resources_are_not_contained_in_other_resources(reviewed, additions, registry):
    resource(additions, "role_app")["parent"] = "asg_app"
    resource(additions, "s3_logs")["parent"] = "aws_region"  # a region group is fine
    result = assess(reviewed, answer(additions), registry=registry, context=CONTEXT)
    n = [r["id"] for r in additions].index("role_app")
    assert result.problems == [
        f"resources[{n}] (role_app)/parent: a iam_role is not inside another resource; leave "
        "parent out (use attached_to, encrypts, source or target to relate it)"
    ]


NAT_QUESTION = {
    "id": "q_nat_per_az",
    "severity": "advisory",
    "related_ids": ["nat_a"],
    "text": "Only one NAT gateway (AZ A). Add one in AZ B so AZ B keeps internet access?",
}


def test_shared_nat_in_dev_needs_an_advisory_question(reviewed, additions, registry):
    shared = [r for r in additions if r["id"] != "nat_b"]
    result = assess(reviewed, answer(shared), registry=registry, context=CONTEXT)
    assert result.problems == [
        "no NAT gateway in us-east-1b: either add one there, or keep the shared NAT gateway and "
        "add an advisory question (related_ids: nat_a) asking whether to add one per zone"
    ]
    asked = assess(reviewed, answer(shared, questions=[NAT_QUESTION]), registry=registry,
                   context=CONTEXT)  # fmt: skip
    assert asked.ok, asked.problems
    assert asked.enriched["questions"][-1]["id"] == "q_nat_per_az"


def test_prod_needs_a_nat_gateway_per_zone(reviewed, additions, registry):
    reviewed["deployment"]["environment"] = "prod"
    shared = [r for r in additions if r["id"] != "nat_b"]
    result = assess(reviewed, answer(shared, questions=[NAT_QUESTION]), registry=registry,
                    context=CONTEXT)  # fmt: skip
    assert any(p.startswith("prod needs a NAT gateway in each zone") and "us-east-1b" in p
               for p in result.problems), result.problems  # fmt: skip


def test_answer_schema_allows_only_supporting_types_and_inferred_origin(additions):
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(answer_schema())
    assert list(validator.iter_errors(answer(additions))) == []
    db = {"id": "rds_2", "type": "rds_instance", "label": "DB", "origin": "inferred",
          "confidence": 0.9, "properties": {}, "rationale": "Another database please."}  # fmt: skip
    assert list(validator.iter_errors(answer([db])))
    engineer = {**copy.deepcopy(additions[0]), "origin": "engineer"}
    assert list(validator.iter_errors(answer([engineer])))
    no_reason = copy.deepcopy(additions[0])
    no_reason.pop("rationale")
    assert list(validator.iter_errors(answer([no_reason])))


def test_where_translates_ir_paths(reviewed, additions):
    from agents.requirements import enrich

    enriched = enrich(reviewed, answer(additions))
    first = len(reviewed["resources"])
    assert _where(f"/resources/{first + 2}/properties", reviewed, enriched) == (
        f"resources[2] ({additions[2]['id']})/properties"
    )
    assert (
        _where("/resources/0/parent", reviewed, enriched) == "reviewed IR resources 'users'/parent"
    )
    assert _where("/deployment/region", reviewed, enriched) == "/deployment/region"


# ---- agent 2: the agent loop --------------------------------------------------------------------


@pytest.fixture
def analysed(store) -> LocalArtifactStore:
    store.write_json(OUTPUT_KEY, ANALYSIS)
    return store


def test_requirements_agent_checks_fixes_and_submits(analysed, additions, registry):
    incomplete = [r for r in additions if r["id"] != "role_rds_monitoring"]
    model = ScriptedModel([
        [use("registry_lookup", {"module": "obs-cloudwatch"})],
        [use("check_enrichment", answer(incomplete))],
        [use("check_enrichment", answer(additions))],
        [text("All checks pass."), use("submit_enrichment", answer(additions))],
    ])  # fmt: skip
    run = run_requirements(analysed, registry=registry, context=CONTEXT, model=model)
    assert run.ok

    lookup = model.requests[1]["tool_results"][0]["content"]
    assert lookup["module"] == "obs-cloudwatch"
    first_check = model.requests[2]["tool_results"][0]["content"]
    assert first_check["ok"] is False
    assert any("enhanced monitoring" in p for p in first_check["problems"])
    second_check = model.requests[3]["tool_results"][0]["content"]
    assert second_check["ok"] is True
    assert second_check["module_calls"] == 11

    enriched = analysed.read_json(ENRICHED_KEY)
    assert enriched["stage"] == "enriched"
    check_ir(enriched)
    results = run_all(enriched, registry=registry, context=CONTEXT)
    assert all(r["ok"] for r in results.values())
    deps = analysed.read_json(DEPENDENCIES_KEY)
    assert deps["resource_modules"]["role_rds_monitoring"]["module"] == "security-iam-role"
    assert analysed.read_json("runs/requirements-1.json")["ok"] is True


def test_requirements_prompt_carries_the_ir_and_analysis(analysed, additions, registry):
    model = ScriptedModel([[use("submit_enrichment", answer(additions))]])
    run_requirements(analysed, registry=registry, context=CONTEXT, model=model)
    prompt = model.requests[0]["messages"][0]["content"][0]["text"]
    assert "<reviewed_ir>" in prompt
    assert "<architecture_analysis>" in prompt
    assert model.requests[0]["tool_names"] == [
        "registry_lookup", "check_enrichment", "submit_enrichment"
    ]  # fmt: skip


def test_kb_search_is_offered_only_with_a_knowledge_base(analysed, additions, registry):
    class FakeKB:
        def retrieve(self, **kwargs):
            return {"retrievalResults": []}

    model = ScriptedModel([
        [use("kb_search", {"query": "internal load balancer", "ir_type": "alb"})],
        [use("submit_enrichment", answer(additions))],
    ])  # fmt: skip
    run_requirements(analysed, registry=registry, context=CONTEXT, kb=("KBID123456", FakeKB()),
                     model=model)  # fmt: skip
    assert "kb_search" in model.requests[0]["tool_names"]
    assert model.requests[1]["tool_results"][0]["status"] == "success"


def test_rejected_submissions_fail_the_run_and_write_nothing(analysed, additions, registry):
    incomplete = [r for r in additions if r["type"] != "kms_key"]
    model = ScriptedModel([[use("submit_enrichment", answer(incomplete))]] * 3)
    with pytest.raises(AgentError, match="3 answers were rejected"):
        run_requirements(analysed, registry=registry, context=CONTEXT, model=model)
    assert not analysed.exists(ENRICHED_KEY)
    assert not analysed.exists(DEPENDENCIES_KEY)
    assert analysed.read_json("runs/requirements-1.json")["ok"] is False


def test_requirements_needs_the_architecture_analysis(store, registry):
    from agents.artifacts import ArtifactError

    with pytest.raises(ArtifactError, match="analysis/architecture.json doesn't exist"):
        run_requirements(store, registry=registry, context=CONTEXT, model=ScriptedModel([]))


def test_a_repair_run_sees_the_errors_and_its_previous_additions(analysed, additions, registry):
    first = ScriptedModel([[use("submit_enrichment", answer(additions))]])
    run_requirements(analysed, registry=registry, context=CONTEXT, model=first)
    assert "<repair_feedback>" not in first.requests[0]["messages"][0]["content"][0]["text"]

    again = ScriptedModel([[use("submit_enrichment", answer(additions))]])
    feedback = ["[policy] policy: NET-002 module.vpc_main.aws_vpc.this: flow logs are off"]
    run_requirements(analysed, registry=registry, context=CONTEXT, model=again,
                     overwrite=True, feedback=feedback)  # fmt: skip
    prompt = again.requests[0]["messages"][0]["content"][0]["text"]
    assert "This is a repair run" in prompt
    block = prompt.split("<repair_feedback>\n", 1)[1].split("\n</repair_feedback>", 1)[0]
    repair = json.loads(block)
    assert repair["errors"] == feedback
    previous = {r["id"] for r in repair["previous_additions"]["resources"]}
    assert previous == {r["id"] for r in additions}
    assert analysed.exists("runs/requirements-2.json")


# ---- facts only the engineer can supply ---------------------------------------------------------


def test_a_drawn_vpc_without_cidr_blocks_for_the_engineer_not_the_agent(
    reviewed, additions, registry
):
    del resource(reviewed["resources"], "vpc_main")["properties"]["cidr"]
    result = assess(reviewed, answer(additions), registry=registry, context=CONTEXT)
    # Accepted: no addition can supply the CIDR, so the agent isn't sent round in circles.
    assert result.ok, result.problems
    assert any("vpc_main: the VPC has no CIDR range" in p for p in result.blocked_by_engineer)
    # The empty module input that follows from it is the engineer's problem too.
    assert any("network-vpc input vpc.cidr" in p for p in result.blocked_by_engineer)
    assert result.enriched is not None
    assert result.dependencies["blocked_by_engineer"] == result.blocked_by_engineer
    assert result.dependencies["module_calls"] == []
    shown = result.for_model()
    assert shown["ok"] and shown["needs_engineer"] == result.blocked_by_engineer


def test_the_agents_own_problems_still_reject_even_when_the_engineer_is_needed(
    reviewed, additions, registry
):
    del resource(reviewed["resources"], "vpc_main")["properties"]["cidr"]
    without_db_key = [r for r in additions if r["id"] != "kms_data"]
    result = assess(reviewed, answer(without_db_key), registry=registry, context=CONTEXT)
    assert not result.ok
    assert result.blocked_by_engineer == []  # fix your own problems first


def test_an_inferred_subnet_without_cidr_is_the_agents_problem(reviewed, additions, registry):
    drawn = next(r for r in reviewed["resources"] if r["type"] == "subnet")
    subnet = {**copy.deepcopy(drawn), "id": "subnet_extra", "origin": "inferred",
              "confidence": 0.8, "rationale": "an extra subnet (test)"}  # fmt: skip
    subnet.pop("evidence", None)
    del subnet["properties"]["cidr"]
    result = assess(reviewed, answer([*additions, subnet]), registry=registry, context=CONTEXT)
    assert not result.ok
    assert any(subnet["id"] in p for p in result.problems)
    assert result.blocked_by_engineer == []
