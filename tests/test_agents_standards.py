"""Agent 3, Standards & Risk (src/agents/standards.py), driven by a scripted model."""

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from agents.artifacts import LocalArtifactStore
from agents.base import AgentError
from agents.standards import NOT_AWS, OUTPUT_KEY, required_risks, run_standards
from agents.testing import ScriptedModel, text, use
from tools.policies import PolicyLibrary
from tools.registry import Registry

ROOT = Path(__file__).resolve().parent.parent
BUCKET = "a2i-registry-123456789012-us-east-1"
LIBRARY = PolicyLibrary.load()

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
def enriched() -> dict:
    return json.loads((ROOT / "src/ir/examples/three_tier_web_enriched.json").read_text())


def make_store(tmp_path, ir: dict) -> LocalArtifactStore:
    store = LocalArtifactStore(tmp_path, ir["job_id"])
    store.write_json("ir/enriched.json", ir)
    store.write_json("analysis/dependencies.json", {
        "resource_modules": {"rds_main": {"call": "rds_main", "module": "data-rds",
                                          "version": "1.0.0"}},
        "decisions": [],
    })  # fmt: skip
    return store


@pytest.fixture
def store(tmp_path, enriched) -> LocalArtifactStore:
    return make_store(tmp_path, enriched)


def good_answer(ir: dict, risks: dict | None = None) -> dict:
    """One finding per policy covering every resource it applies to (auto_remediated), with
    the given (policy, resource) pairs as risks."""
    risks = risks or {}
    findings, register = [], []
    for policy in LIBRARY:
        ids = [r["id"] for r in ir["resources"]
               if r["type"] not in NOT_AWS and LIBRARY.applies_to(policy, r["type"])]  # fmt: skip
        normal = [i for i in ids if (policy.id, i) not in risks]
        if normal:
            findings.append({"policy_id": policy.id, "resource_ids": normal,
                             "status": "auto_remediated",
                             "evidence": "The module enforces this by default."})  # fmt: skip
        for rid in ids:
            if (policy.id, rid) in risks:
                findings.append({"policy_id": policy.id, "resource_ids": [rid], "status": "risk",
                                 "evidence": risks[(policy.id, rid)]})  # fmt: skip
                register.append({
                    "id": f"risk_{policy.id.lower().replace('-', '_')}_{rid}",
                    "policy_id": policy.id, "severity": policy.severity, "resource_ids": [rid],
                    "description": risks[(policy.id, rid)],
                    "recommendation": "Move it to a private subnet in the diagram.",
                })  # fmt: skip
    return {"findings": findings, "risks": register, "summary": "All policies are met."}


def run(store, registry, replies):
    model = ScriptedModel(replies)
    return run_standards(store, registry=registry, model=model), model


def rejected(model, request=1) -> list[str]:
    return model.requests[request]["tool_results"][0]["content"]["problems"]


# ---- accepted -----------------------------------------------------------------------------------


def test_a_complete_report_is_written_with_the_policy_versions(store, registry, enriched):
    answer = good_answer(enriched)
    result, model = run(store, registry, [
        [use("list_policies", {})],
        [use("read_policy", {"policy_id": "RDS-001"})],
        [use("registry_lookup", {"module": "data-rds"})],
        [text("Done."), use("submit_standards", answer)],
    ])  # fmt: skip
    assert result.ok
    saved = store.read_json(OUTPUT_KEY)
    assert saved["findings"] == answer["findings"]
    assert saved["policy_versions"] == LIBRARY.versions()
    assert len(model.requests[1]["tool_results"][0]["content"]["policies"]) == 15
    assert "package a2i.policies.rds_001" in model.requests[2]["tool_results"][0]["content"]["rego"]
    assert model.requests[3]["tool_results"][0]["content"]["module"] == "data-rds"
    assert model.requests[0]["tool_names"] == [
        "list_policies", "read_policy", "registry_lookup", "submit_standards"
    ]  # fmt: skip
    prompt = model.requests[0]["messages"][0]["content"][0]["text"]
    assert "<enriched_ir>" in prompt
    assert "<dependencies>" in prompt


def test_unknown_policy_in_read_policy_is_explained(store, registry, enriched):
    _, model = run(store, registry, [
        [use("read_policy", {"policy_id": "XYZ-001"})],
        [use("submit_standards", good_answer(enriched))],
    ])  # fmt: skip
    result = model.requests[1]["tool_results"][0]
    assert result["status"] == "error"
    assert "no policy 'XYZ-001'" in result["content"]["message"]


# ---- the checks ---------------------------------------------------------------------------------


def test_every_policy_and_resource_pair_needs_a_finding(store, registry, enriched):
    answer = good_answer(enriched)
    answer["findings"] = [f for f in answer["findings"] if f["policy_id"] != "RDS-002"]
    _, model = run(store, registry, [[use("submit_standards", answer)],
                                     [use("submit_standards", good_answer(enriched))]])  # fmt: skip
    assert "no finding for: RDS-002/rds_main" in rejected(model)


def test_findings_must_fit_the_policy_and_the_ir(store, registry, enriched):
    answer = good_answer(enriched)
    answer["findings"].append({"policy_id": "RDS-001", "resource_ids": ["s3_assets"],
                               "status": "pass", "evidence": "x"})  # fmt: skip
    answer["findings"].append({"policy_id": "RDS-002", "resource_ids": ["rds_main", "redis"],
                               "status": "pass", "evidence": "x"})  # fmt: skip
    answer["findings"].append({"policy_id": "IAM-009", "resource_ids": ["role_app"],
                               "status": "pass", "evidence": "x"})  # fmt: skip
    _, model = run(store, registry, [[use("submit_standards", answer)],
                                     [use("submit_standards", good_answer(enriched))]])  # fmt: skip
    problems = rejected(model)
    n = len(answer["findings"])
    assert f"findings/{n - 3}: RDS-001 doesn't apply to s3_assets (s3_bucket)" in problems
    assert f"findings/{n - 2}: RDS-002 / rds_main has more than one finding" in problems
    assert f"findings/{n - 2}: 'redis' is not a resource id in the IR" in problems
    assert f"findings/{n - 1}: no policy 'IAM-009' (see list_policies)" in problems


def test_external_actors_are_not_checked(store, registry, enriched):
    answer = good_answer(enriched)
    tag = next(f for f in answer["findings"] if f["policy_id"] == "TAG-001")
    assert "users" not in tag["resource_ids"]  # TAG-001 applies to all *deployed* resources
    tag["resource_ids"].append("users")
    _, model = run(store, registry, [[use("submit_standards", answer)],
                                     [use("submit_standards", good_answer(enriched))]])  # fmt: skip
    assert any("TAG-001 doesn't apply to users (external_actor)" in p for p in rejected(model))


def test_risks_and_the_register_must_match(store, registry, enriched):
    answer = good_answer(enriched)
    rds = next(f for f in answer["findings"] if f["policy_id"] == "RDS-004")
    rds["status"] = "risk"  # a risk without a register entry
    answer["risks"].append({
        "id": "risk_s3", "policy_id": "S3-001", "severity": "low", "resource_ids": ["s3_assets"],
        "description": "x", "recommendation": "y",
    })  # fmt: skip
    _, model = run(store, registry, [[use("submit_standards", answer)],
                                     [use("submit_standards", good_answer(enriched))]])  # fmt: skip
    problems = rejected(model)
    assert "RDS-004 / rds_main is a risk but has no risk-register entry" in problems
    assert ("risks/0: S3-001 / s3_assets is in the risk register but its finding says "
            "'auto_remediated'") in problems  # fmt: skip


def test_a_database_drawn_in_a_public_subnet_must_be_a_risk(tmp_path, registry, enriched):
    next(r for r in enriched["resources"] if r["id"] == "rds_main")["parent"] = "subnet_public_a"
    store = make_store(tmp_path, enriched)
    assert required_risks(enriched) == {
        ("RDS-001", "rds_main"): "rds_main is drawn in public subnet subnet_public_a"
    }
    hidden = good_answer(enriched)  # says auto_remediated: the module would quietly move it
    honest = good_answer(enriched, {("RDS-001", "rds_main"): "Drawn in a public subnet."})
    result, model = run(store, registry, [[use("submit_standards", hidden)],
                                          [use("submit_standards", honest)]])  # fmt: skip
    assert any(p.startswith("RDS-001 / rds_main must be a risk: rds_main is drawn in public "
                            "subnet subnet_public_a") for p in rejected(model))  # fmt: skip
    saved = store.read_json(OUTPUT_KEY)
    assert [r["policy_id"] for r in saved["risks"]] == ["RDS-001"]
    assert result.ok


def test_servers_drawn_in_a_public_subnet_must_be_a_risk(enriched):
    next(r for r in enriched["resources"] if r["id"] == "asg_app")["parent"] = "subnet_public_a"
    assert ("EC2-002", "asg_app") in required_risks(enriched)


def test_needs_an_enriched_ir(tmp_path, registry, enriched):
    store = make_store(tmp_path, {**enriched, "stage": "reviewed"})
    with pytest.raises(ValueError, match="not 'enriched'"):
        run_standards(store, registry=registry, model=ScriptedModel([]))


def test_failed_run_is_recorded_and_writes_nothing(store, registry, enriched):
    bad = copy.deepcopy(good_answer(enriched))
    bad["findings"] = bad["findings"][:1]
    with pytest.raises(AgentError):
        run(store, registry, [[use("submit_standards", bad)]] * 3)
    assert not store.exists(OUTPUT_KEY)
    assert store.read_json("runs/standards-1.json")["ok"] is False


def test_a_re_check_sees_the_policy_errors_of_the_failed_plan(store, enriched):
    feedback = ["[policy] policy: NET-002 module.vpc_main.aws_vpc.this: flow logs are off"]
    model = ScriptedModel([[use("submit_standards", good_answer(enriched))]])
    run_standards(store, registry=None, model=model, feedback=feedback)
    prompt = model.requests[0]["messages"][0]["content"][0]["text"]
    assert "re-check after a failed attempt" in prompt
    assert "NET-002 module.vpc_main.aws_vpc.this" in prompt
