"""The Central AI Orchestrator (src/agents/orchestrator.py): a scripted Claude drives stand-in
agents and a stand-in validation step, so every rule can be tested without AWS or cost."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from agents.artifacts import LocalArtifactStore
from agents.base import AgentError, AgentRun
from agents.generation import TOOL_NAMES, folder, report_key
from agents.orchestrator import REPORT_KEY, JobConfig, run_job
from agents.testing import ScriptedModel, text, use
from tools.generation import GenerationContext
from tools.registry import Registry
from tools.validation import ValidationError, ValidationReport

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "src/ir/examples"
CONTEXT = GenerationContext("123456789012")


def agent_run(agent: str, output) -> AgentRun:
    return AgentRun(agent, "scripted", "low", ok=True, output=output, seconds=1.0, model_calls=2,
                    usage={"input_tokens": 100, "output_tokens": 10})  # fmt: skip


class Fakes:
    """Stand-ins for the four agents and the validation step. They write what the real ones
    would (in miniature) and record how they were called."""

    def __init__(self, outcomes=("generated",), reports=(True,), variables=(), same_ir=False,
                 blocked_by_engineer=()):  # fmt: skip
        self.blocked_by_engineer = list(blocked_by_engineer)
        self.outcomes = list(outcomes)
        self.reports = list(reports)
        self.variables = list(variables)
        self.same_ir = same_ir
        self.calls: list[tuple[str, dict]] = []
        self.validations: list[dict] = []
        self.fail: dict[str, int] = {}  # agent -> how many of its next runs fail

    def _maybe_fail(self, agent: str) -> None:
        if self.fail.get(agent):
            self.fail[agent] -= 1
            run = AgentRun(agent, "scripted", "low", error="3 answers were rejected")
            raise AgentError(run)

    def architecture(self, store, model=None, overwrite=False):
        self.calls.append(("architecture", {"overwrite": overwrite}))
        self._maybe_fail("architecture")
        store.write_json("analysis/architecture.json", {
            "pattern": "three_tier_web", "summary": "A three-tier web app.",
            "tiers": [{"name": "web"}, {"name": "app"}, {"name": "data"}], "concerns": [],
        }, overwrite=True)  # fmt: skip
        return agent_run("architecture", {})

    def requirements(self, store, model=None, overwrite=False, feedback=None):
        self.calls.append(("requirements", {"feedback": feedback}))
        self._maybe_fail("requirements")
        n = sum(c[0] == "requirements" for c in self.calls)
        ir = json.loads((EXAMPLES / "three_tier_web_enriched.json").read_text())
        if not self.same_ir:
            ir["resources"][0]["name"] = f"{ir['resources'][0].get('name', 'vpc')} v{n}"
        store.write_json("ir/enriched.json", ir, overwrite=True)
        dependencies = {"build_order": []}
        if self.blocked_by_engineer:
            dependencies["blocked_by_engineer"] = self.blocked_by_engineer
        store.write_json("analysis/dependencies.json", dependencies, overwrite=True)
        return agent_run("requirements", {"resources": [], "notes": [f"version {n}"]})

    def standards(self, store, model=None, overwrite=False, feedback=None):
        self.calls.append(("standards", {"feedback": feedback}))
        self._maybe_fail("standards")
        store.write_json("analysis/standards.json", {
            "findings": [{"status": "pass"}, {"status": "auto_remediated"}],
            "summary": "No risks.", "risks": [],
        }, overwrite=True)  # fmt: skip
        return agent_run("standards", {})

    def generation(self, store, model=None, attempt=1):
        self.calls.append(("generation", {"attempt": attempt}))
        self._maybe_fail("generation")
        outcome = self.outcomes.pop(0)
        blocking = [] if outcome == "generated" else [
            {"problem_ids": ["database-1"], "fix_by": "requirements",
             "explanation": "No KMS key encrypts the database."}]  # fmt: skip
        if outcome == "generated":
            store.write_json(f"{folder(attempt)}/generation.json",
                             {"variables": self.variables})  # fmt: skip
        store.write_json(report_key(attempt), {
            "attempt": attempt, "warnings": [],
            "blocking_problems": {} if outcome == "generated" else {
                "database-1": "generate_database: rds_main: no KMS key encrypts the database"},
        })  # fmt: skip
        return agent_run("generation", {"outcome": outcome, "summary": f"attempt {attempt}",
                                        "blocking": blocking})  # fmt: skip

    def validator(self, store, attempt, *, plan, variables, placeholders, plugin_cache):
        self.validations.append(
            {
                "store": store,
                "attempt": attempt,
                "plan": plan,
                "variables": variables,
                "placeholders": placeholders,
            }
        )
        passed = self.reports.pop(0)
        if passed is True:
            return ValidationReport(True, plan)
        if passed == "environment":
            errors = [ValidationError("init", "environment", "No valid credential sources")]
        else:
            errors = [ValidationError("policy", "policy", "flow logs are off", rule_id="NET-002",
                                      resource="module.vpc_main.aws_vpc.this")]  # fmt: skip
        return ValidationReport(False, plan, errors=errors)

    def runners(self):
        return {"architecture": self.architecture, "requirements": self.requirements,
                "standards": self.standards, "generation": self.generation}  # fmt: skip


@pytest.fixture
def store(tmp_path) -> LocalArtifactStore:
    reviewed = json.loads((EXAMPLES / "three_tier_web_reviewed.json").read_text())
    store = LocalArtifactStore(tmp_path, reviewed["job_id"])
    store.write_json("ir/reviewed.json", reviewed)
    return store


def config(**kw) -> JobConfig:
    return JobConfig(registry=None, context=CONTEXT, **kw)  # registry: unused by the fakes


def why(reason: str) -> dict:
    return {"reason": reason}


PIPELINE = [
    [use("run_architecture_agent", why("start"))],
    [use("run_requirements_agent", why("enrich"))],
    [use("run_standards_agent", why("check policies"))],
    [use("run_generation_agent", why("attempt 1"))],
    [use("validate_terraform", {})],
]


def report(status: str, summary: str = "Done.") -> list:
    return [use("submit_job_report", {"status": status, "summary": summary, "next_steps": []})]


def run(store, fakes, replies, **kw):
    model = ScriptedModel(replies)
    result = run_job(store, kw.pop("config", config()), model=model, runners=fakes.runners(),
                     validator=fakes.validator, **kw)  # fmt: skip
    return result, model


def results(model) -> list[dict]:
    """Every tool result the orchestrator saw, in order."""
    return [r for req in model.requests for r in req["tool_results"]]


# ---- the happy path ----------------------------------------------------------------------------


def test_the_orchestrator_runs_the_pipeline_and_reports(store):
    fakes = Fakes()
    result, model = run(store, fakes, [*PIPELINE, report("succeeded", "Built it.")])

    assert result.status == "succeeded"
    assert [c[0] for c in fakes.calls] == ["architecture", "requirements", "standards",
                                           "generation"]  # fmt: skip
    assert fakes.calls[1][1]["feedback"] is None, "no feedback on the first run"
    validated = fakes.validations[0]
    assert validated["store"] is store and validated["attempt"] == 1

    saved = store.read_json(REPORT_KEY)
    assert saved == result.report
    assert saved["status"] == "succeeded" and saved["summary"] == "Built it."
    assert [a["passed"] for a in saved["attempts"]] == [True]
    assert [r["agent"] for r in saved["agent_runs"]] == [
        "architecture",
        "requirements",
        "standards",
        "generation",
        "orchestrator",
    ]
    assert saved["totals"]["input_tokens"] >= 400
    assert store.exists("runs/orchestrator-1.json")
    assert store.exists("ir/history/enriched-1.json")
    assert store.exists("analysis/history/standards-1.json")

    tool_names = model.requests[0]["tool_names"]
    assert tool_names == ["run_architecture_agent", "run_requirements_agent",
                          "run_standards_agent", "run_generation_agent", "validate_terraform",
                          "read_artifact", "list_artifacts", "submit_job_report"]  # fmt: skip
    assert "plan_and_policy_check" in model.requests[0]["messages"][0]["content"][0]["text"]


def test_tools_asked_for_together_run_one_after_another(store):
    fakes = Fakes()
    together = [[use("run_architecture_agent", why("first")),
                 use("run_requirements_agent", why("second")),
                 use("run_standards_agent", why("third"))]]  # fmt: skip
    result, model = run(store, fakes, [*together, *PIPELINE[3:], report("succeeded")])
    assert [r["status"] for r in model.requests[1]["tool_results"]] == ["success"] * 3
    assert result.status == "succeeded"


# ---- the order and the limits ------------------------------------------------------------------


def test_agents_out_of_order_are_refused(store):
    fakes = Fakes()
    early = [
        [use("run_generation_agent", why("too early"))],
        [use("run_standards_agent", why("too early"))],
        [use("run_requirements_agent", why("too early"))],
        [use("validate_terraform", {})],
    ]
    result, model = run(store, fakes, [*early, *PIPELINE, report("succeeded")])
    refusals = [r["content"]["message"] for r in results(model)[:4]]
    assert "run the standards agent on the current enriched IR first" in refusals[0]
    assert "run the requirements agent first" in refusals[1]
    assert "run the architecture agent first" in refusals[2]
    assert "no generated attempt to validate" in refusals[3]
    assert fakes.calls[0][0] == "architecture", "nothing ran before the architecture agent"
    assert result.status == "succeeded"


def test_finished_steps_are_not_run_again(store):
    fakes = Fakes()
    again = [
        [use("run_architecture_agent", why("again"))],
        [use("run_requirements_agent", why("again"))],
        [use("run_standards_agent", why("again"))],
        [use("run_generation_agent", why("again"))],
        [use("validate_terraform", {})],
    ]
    result, model = run(store, fakes, [*PIPELINE, *again, report("succeeded")])
    refusals = [r["content"]["message"] for r in results(model)[5:10]]
    assert "doesn't change in a repair" in refusals[0]
    assert "re-runs only to repair a failed attempt" in refusals[1]
    assert "already matches the current enriched IR" in refusals[2]
    assert "passed every check; submit the job report" in refusals[3]
    assert "already validated" in refusals[4]
    assert len(fakes.calls) == 4


def test_an_attempt_must_be_validated_before_the_next(store):
    fakes = Fakes(outcomes=["generated", "generated"])
    replies = [*PIPELINE[:4], [use("run_generation_agent", why("skip validation"))],
               [use("validate_terraform", {})], report("succeeded")]  # fmt: skip
    _, model = run(store, fakes, replies)
    assert "validate attempt 1 first" in results(model)[4]["content"]["message"]


# ---- repair ------------------------------------------------------------------------------------


def test_a_failed_attempt_is_repaired_through_requirements(store):
    fakes = Fakes(outcomes=["generated", "generated"], reports=[False, True])
    repair = [
        [
            use(
                "run_requirements_agent",
                {"reason": "NET-002 failed", "guidance": "make sure flow logs have a key"},
            )
        ],
        [use("run_standards_agent", why("re-check"))],
        [use("run_generation_agent", why("attempt 2"))],
        [use("validate_terraform", {})],
    ]
    result, model = run(store, fakes, [*PIPELINE, *repair, report("succeeded", "Second try.")])

    validation = results(model)[4]["content"]
    assert validation["passed"] is False and validation["error_categories"] == ["policy"]
    assert validation["attempts_left"] == 2
    assert any("NET-002" in e for e in validation["errors"])

    feedback = fakes.calls[4][1]["feedback"]
    assert any("[policy] policy: NET-002 module.vpc_main.aws_vpc.this" in f for f in feedback)
    assert feedback[-1] == "orchestrator guidance: make sure flow logs have a key"
    standards_feedback = fakes.calls[5][1]["feedback"]
    assert standards_feedback and all("[policy]" in f for f in standards_feedback)
    assert fakes.calls[6] == ("generation", {"attempt": 2})

    assert result.status == "succeeded"
    assert [(a["n"], a["passed"]) for a in result.report["attempts"]] == [(1, False), (2, True)]
    assert result.report["attempts"][0]["error_categories"] == ["policy"]
    assert store.exists("ir/history/enriched-2.json")
    assert store.exists("ir/history/enriched-1.json")


def test_a_blocked_attempt_gives_requirements_the_blocking_problems(store):
    fakes = Fakes(outcomes=["blocked", "generated"], reports=[True])
    replies = [*PIPELINE[:4],
               [use("run_requirements_agent", why("blocked"))],
               [use("run_standards_agent", why("re-check"))],
               [use("run_generation_agent", why("attempt 2"))],
               [use("validate_terraform", {})], report("succeeded")]  # fmt: skip
    result, model = run(store, fakes, replies)
    blocked = results(model)[3]["content"]
    assert blocked["outcome"] == "blocked" and blocked["blocking"][0]["fix_by"] == "requirements"
    feedback = fakes.calls[4][1]["feedback"]
    assert feedback[0].startswith("database-1: generate_database: rds_main")
    assert "(requirements to fix)" in feedback[1]
    assert result.status == "succeeded"


def test_generation_from_an_unchanged_ir_is_refused(store):
    fakes = Fakes(outcomes=["generated", "generated"], reports=[False], same_ir=True)
    replies = [*PIPELINE,
               [use("run_generation_agent", why("just try again"))],
               [use("run_requirements_agent", why("repair"))],
               [use("run_standards_agent", why("re-check"))],
               [use("run_generation_agent", why("same IR again"))],
               report("needs_attention")]  # fmt: skip
    result, model = run(store, fakes, replies)
    messages = [r["content"]["message"] for r in results(model)[5:] if r["status"] == "error"]
    assert "unchanged since attempt 1" in messages[0], "no new attempt without a repair"
    assert "unchanged since attempt 1" in messages[1], "a repair that changed nothing"
    assert [c[0] for c in fakes.calls].count("generation") == 1
    assert result.status == "needs_attention"


def test_requirements_runs_once_per_failed_attempt(store):
    fakes = Fakes(outcomes=["generated"], reports=[False])
    replies = [*PIPELINE,
               [use("run_requirements_agent", why("repair"))],
               [use("run_requirements_agent", why("again"))],
               report("needs_attention")]  # fmt: skip
    _, model = run(store, fakes, replies)
    assert "already ran after the last attempt" in results(model)[6]["content"]["message"]


def test_at_most_three_attempts(store):
    fakes = Fakes(outcomes=["generated"] * 3, reports=[False] * 3)
    repair = [[use("run_requirements_agent", why("repair"))],
              [use("run_standards_agent", why("re-check"))],
              [use("run_generation_agent", why("again"))],
              [use("validate_terraform", {})]]  # fmt: skip
    replies = [*PIPELINE, *repair, *repair, *repair[:3], report("needs_attention")]
    result, model = run(store, fakes, replies)
    assert "all 3 attempts are used" in results(model)[-1]["content"]["message"]
    assert len(result.report["attempts"]) == 3
    assert result.status == "needs_attention"


# ---- the report ----------------------------------------------------------------------------


def test_the_status_must_match_what_happened(store):
    fakes = Fakes(outcomes=["generated"], reports=[False])
    replies = [report("needs_attention"), *PIPELINE, report("succeeded"),
               report("needs_attention", "Policy NET-002 failed.")]  # fmt: skip
    result, model = run(store, fakes, replies)
    rejected = result.orchestrator.rejected_submissions
    assert "hasn't finished and nothing has failed" in rejected[0][0]
    assert "must be needs_attention (the last attempt failed)" in rejected[1][0]
    assert result.status == "needs_attention"


def test_failed_is_only_for_something_that_could_not_run(store):
    fakes = Fakes(outcomes=["generated"], reports=[False])
    result, _ = run(store, fakes, [*PIPELINE, report("failed"), report("needs_attention")])
    assert "must be needs_attention" in result.orchestrator.rejected_submissions[0][0]
    assert result.status == "needs_attention"


def test_success_must_be_reported_as_success(store):
    fakes = Fakes()
    result, _ = run(store, fakes, [*PIPELINE, report("needs_attention"), report("succeeded")])
    assert "must be succeeded" in result.orchestrator.rejected_submissions[0][0]
    assert result.status == "succeeded"


def test_an_agent_that_gives_no_answer_lets_the_job_fail(store):
    fakes = Fakes()
    fakes.fail["requirements"] = 2
    replies = [PIPELINE[0], PIPELINE[1], [use("run_requirements_agent", why("retry once"))],
               report("failed", "Requirements failed twice.")]  # fmt: skip
    result, model = run(store, fakes, replies)
    error = results(model)[1]
    assert error["status"] == "error" and "gave no accepted answer" in error["content"]["message"]
    assert result.status == "failed"
    assert result.report["errors"] == ["requirements agent: 3 answers were rejected"] * 2
    assert [r["ok"] for r in result.report["agent_runs"][:3]] == [True, False, False]


def test_an_environment_error_lets_the_job_fail(store):
    fakes = Fakes(reports=["environment"])
    result, model = run(store, fakes, [*PIPELINE, report("failed", "No credentials.")])
    assert results(model)[4]["content"]["error_categories"] == ["environment"]
    assert result.status == "failed"


def test_an_orchestrator_without_a_report_is_a_failed_job(store):
    fakes = Fakes()
    result, _ = run(store, fakes, [PIPELINE[0], [text("I am done.")], [text("Really done.")]])
    assert result.status == "failed"
    assert "gave no report" in result.report["summary"]
    assert store.read_json(REPORT_KEY)["status"] == "failed"
    assert store.exists("runs/orchestrator-1.json")


def test_a_model_error_is_a_failed_job(store):
    fakes = Fakes()
    result, _ = run(store, fakes, [PIPELINE[0], [RuntimeError("ThrottlingException")]])
    assert result.status == "failed" and "ThrottlingException" in result.report["summary"]


# ---- plan variables ----------------------------------------------------------------------------


def test_plan_gets_a_placeholder_only_for_variables_the_attempt_declares(store):
    fakes = Fakes(variables=["certificate_arn"])
    result, model = run(store, fakes, [*PIPELINE, report("succeeded")],
                        config=config(plan=True))  # fmt: skip
    v = fakes.validations[0]
    assert v["plan"] is True
    cert = v["variables"]["certificate_arn"]
    assert cert.startswith("arn:aws:acm:us-east-1:123456789012:certificate/0000")
    assert v["placeholders"] == {"certificate_arn": cert}
    assert results(model)[4]["content"]["placeholder_values"] == {"certificate_arn": cert}
    assert result.report["attempts"][0]["placeholders"] == {"certificate_arn": cert}

    fakes = Fakes(variables=[])
    store2 = LocalArtifactStore(store.path.parent / "other", store.job_id)
    store2.write_json("ir/reviewed.json", store.read_json("ir/reviewed.json"))
    run(store2, fakes, [*PIPELINE, report("succeeded")], config=config(plan=True))
    assert fakes.validations[0]["variables"] == {}, "no -var for an undeclared variable"


# ---- with the real Generation agent ------------------------------------------------------------

_spec = importlib.util.spec_from_file_location(
    "publish_modules", ROOT / "scripts/publish_modules.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["publish_modules"] = pm
_spec.loader.exec_module(pm)


def test_the_real_generation_agent_inside_the_orchestrator(store):
    bucket = "a2i-registry-123456789012-us-east-1"
    modules = pm.load_modules(ROOT / "modules", bucket, "us-east-1")
    registry = Registry(
        json.loads(
            json.dumps(pm.build_index(modules, None, bucket, "us-east-1", "2026-12-24T10:00:00Z"))
        )
    )
    fakes = Fakes(same_ir=True)
    runners = fakes.runners()
    del runners["generation"]  # the real agent 4, with a scripted model
    agent4 = ScriptedModel([
        [use(name, {}) for name in TOOL_NAMES],
        [use("assemble_terraform", {})],
        [use("submit_generation", {"outcome": "generated", "summary": "ok", "blocking": []})],
    ])  # fmt: skip
    result = run_job(
        store, JobConfig(registry=registry, context=CONTEXT),
        model=ScriptedModel([*PIPELINE, report("succeeded")]),
        models={"generation": agent4}, runners=runners, validator=fakes.validator,
    )  # fmt: skip
    assert result.status == "succeeded"
    assert store.exists("terraform/attempt-1/main.tf")
    assert store.read_json("analysis/generation/attempt-1.json")["outcome"] == "generated"
    assert store.exists("runs/generation-1.json")


class FakesWithOpenQuestion(Fakes):
    def requirements(self, store, **kw):
        run = super().requirements(store, **kw)
        ir = store.read_json("ir/enriched.json")
        ir["questions"].append({"id": "q_nat_per_az", "severity": "advisory",
                                "text": "Add a NAT gateway per zone?",
                                "related_ids": ["nat_a"]})  # fmt: skip
        store.write_json("ir/enriched.json", ir, overwrite=True)
        return run


def test_the_orchestrator_is_given_facts_not_left_to_guess(store):
    fakes = FakesWithOpenQuestion()
    result, model = run(store, fakes, [*PIPELINE, report("succeeded")])
    enriched = store.read_json("ir/enriched.json")
    requirements = results(model)[1]["content"]
    assert requirements["open_questions"] == [
        {"id": "q_nat_per_az", "text": "Add a NAT gateway per zone?"}
    ]
    assert [q["id"] for q in requirements["open_questions"]] == [
        q["id"] for q in enriched["questions"] if q.get("answer") is None
    ]
    assert [q["id"] for q in requirements["answered_questions"]] == [
        q["id"] for q in enriched["questions"] if q.get("answer") is not None
    ]
    assert all("answer" in q for q in requirements["answered_questions"])

    request = model.requests[0]
    assert '"alarm_topics_given": 0' in request["messages"][0]["content"][0]["text"]
    assert "Never say a decision was accepted" in request["system_prompt"]


def test_the_local_validator_checks_the_attempt_folders_of_the_job(store, monkeypatch):
    from agents import orchestrator

    seen = {}

    def fake_validate(tf_dir, out_dir, **kw):
        seen.update(tf_dir=tf_dir, out_dir=out_dir, **kw)
        return ValidationReport(True, False)

    monkeypatch.setattr(orchestrator, "validate_attempt", fake_validate)
    orchestrator.local_validator(store, 2, plan=False)
    assert seen["tf_dir"] == store.path / "terraform/attempt-2"
    assert seen["out_dir"] == store.path / "validation/attempt-2"


# ---- facts only the engineer can supply ---------------------------------------------------------

MISSING = [
    "generate_network: vpc_main: the VPC has no CIDR range",
    "generate_database: rds_main: the database engine is not known (postgres, mysql, mariadb)",
]


def test_missing_facts_stop_the_job_for_the_engineer_at_once(store):
    fakes = Fakes(blocked_by_engineer=MISSING)
    replies = [
        PIPELINE[0], PIPELINE[1],
        [use("run_requirements_agent", why("try again"))],
        [use("run_standards_agent", why("check anyway"))],
        [use("run_generation_agent", why("generate anyway"))],
        report("failed", "Stuck."),
        [use("submit_job_report", {"status": "needs_attention",
                                   "summary": "The reviewed IR lacks a CIDR and the engine.",
                                   "next_steps": ["Add the VPC CIDR.", "Set the RDS engine."]})],
    ]  # fmt: skip
    result, model = run(store, fakes, replies)

    seen = results(model)
    assert seen[1]["content"]["blocked_by_engineer"] == MISSING
    assert "needs_attention" in seen[1]["content"]["next"]
    for refused in seen[2:5]:  # another Requirements run, Standards and Generation
        assert refused["status"] == "error"
        assert "only the engineer can supply" in refused["content"]["message"]
    assert "must be needs_attention" in result.orchestrator.rejected_submissions[0][0]
    assert [c[0] for c in fakes.calls] == ["architecture", "requirements"]
    assert result.status == "needs_attention"
    assert result.report["blocked_by_engineer"] == MISSING
    assert result.report["next_steps"] == ["Add the VPC CIDR.", "Set the RDS engine."]


def test_next_steps_may_be_left_out_of_the_report(store):
    fakes = Fakes()
    replies = [*PIPELINE, [use("submit_job_report", {"status": "succeeded", "summary": "Built."})]]
    result, _ = run(store, fakes, replies)
    assert result.status == "succeeded"
    assert result.orchestrator.rejected_submissions == []
    assert result.report["next_steps"] == []
