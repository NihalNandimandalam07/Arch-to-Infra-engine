"""Agent 4, Terraform Generation (src/agents/generation.py), driven by a scripted model."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from agents.artifacts import LocalArtifactStore
from agents.base import AgentError
from agents.generation import (
    TOOL_NAMES,
    folder,
    ir_sha256,
    report_key,
    run_generation,
)
from agents.testing import ScriptedModel, text, use
from tools.assembly import TF_FILES
from tools.generation import GenerationContext
from tools.registry import Registry

ROOT = Path(__file__).resolve().parent.parent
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


def enriched_ir(without: tuple[str, ...] = ()) -> dict:
    ir = json.loads((ROOT / "src/ir/examples/three_tier_web_enriched.json").read_text())
    ir["resources"] = [r for r in ir["resources"] if r["id"] not in without]
    return ir


def make_store(tmp_path, ir: dict) -> LocalArtifactStore:
    store = LocalArtifactStore(tmp_path, ir["job_id"])
    store.write_json("ir/enriched.json", ir)
    store.write_json(
        "analysis/dependencies.json",
        {"build_order": [], "decisions": [], "warnings": [], "variables": []},
    )
    store.write_json("analysis/standards.json", {
        "findings": [], "summary": "No risks.", "risks": [],
    })  # fmt: skip
    return store


ALL_TOOLS = [use(name, {}) for name in TOOL_NAMES]


def blocking_ids(messages: list[dict]) -> list[str]:
    """Every blocking problem id the tools have returned so far in the conversation."""
    ids = []
    for m in messages:
        for block in m.get("content", []):
            result = block.get("toolResult")
            if not result:
                continue
            try:
                body = json.loads("".join(c.get("text", "") for c in result["content"]))
            except json.JSONDecodeError:
                continue
            for p in body.get("problems", []) if isinstance(body, dict) else []:
                if isinstance(p, dict) and (
                    p.get("severity") == "blocking" or p.get("id", "").startswith("assembly-")
                ):
                    ids.append(p["id"])
    return ids


def test_generated_attempt_is_written_with_its_report(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir())
    model = ScriptedModel([
        ALL_TOOLS,
        [use("assemble_terraform", {})],
        [use("submit_generation", {"outcome": "generated", "summary": "11 modules.",
                                   "blocking": []})],
    ])  # fmt: skip
    run = run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)

    assert run.ok and run.output["outcome"] == "generated"
    files = set(store.list(folder(1)))
    assert files == {f"{folder(1)}/{n}" for n in (*TF_FILES, "generation.json")}
    assembled = model.requests[2]["tool_results"][0]["content"]
    assert assembled["ok"] and assembled["folder"] == "terraform/attempt-1"
    assert assembled["module_blocks"] == len(assembled["build_order"]) > 5

    report = store.read_json(report_key(1))
    assert report["attempt"] == 1 and report["folder"] == "terraform/attempt-1"
    assert report["ir_sha256"] == ir_sha256(store)
    assert report["blocking_problems"] == {}
    assert store.exists("runs/generation-1.json")


def test_the_live_slip_is_recovered_and_blocking_may_be_left_out(tmp_path, registry):
    """As seen live: the summary swallowed the blocking parameter. Recovered, not rejected."""
    store = make_store(tmp_path, enriched_ir())
    summary = (
        'Generated 11 modules.\n\nNo blocking problems.</parameter>\n<parameter name="blocking">[]'
    )
    model = ScriptedModel([
        ALL_TOOLS,
        [use("assemble_terraform", {})],
        [use("submit_generation", {"outcome": "generated", "summary": summary})],
    ])  # fmt: skip
    run = run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    assert run.ok and run.rejected_submissions == []
    assert run.repaired_parameters == ["summary -> blocking"]
    assert run.output["summary"] == "Generated 11 modules.\n\nNo blocking problems."
    assert store.read_json(report_key(1))["blocking"] == []

    store2 = make_store(tmp_path / "plain", enriched_ir())
    model2 = ScriptedModel([
        ALL_TOOLS,
        [use("assemble_terraform", {})],
        [use("submit_generation", {"outcome": "generated", "summary": "11 modules."})],
    ])  # fmt: skip
    run2 = run_generation(store2, registry=registry, context=CONTEXT, attempt=1, model=model2)
    assert run2.ok and run2.output["blocking"] == []


def test_tools_read_the_stored_ir_and_number_their_problems(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir(without=("kms_data",)))
    model = ScriptedModel([ALL_TOOLS, [text("stop")], [text("still nothing")]])
    with pytest.raises(AgentError):
        run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    results = {r["content"]["tool"]: r["content"] for r in model.requests[1]["tool_results"]}
    assert set(results) == {n.removeprefix("generate_") for n in TOOL_NAMES}
    database = results["database"]["problems"]
    assert database[0]["id"] == "database-1" and database[0]["severity"] == "blocking"
    assert model.requests[0]["tool_names"][:7] == [*TOOL_NAMES, "assemble_terraform"]


def test_submitting_before_calling_the_tools_is_rejected(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir())
    answer = {"outcome": "generated", "summary": "Done.", "blocking": []}
    model = ScriptedModel([
        [use("submit_generation", answer)],
        ALL_TOOLS,
        [use("submit_generation", answer)],
        [use("assemble_terraform", {})],
        [use("submit_generation", answer)],
    ])  # fmt: skip
    run = run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    first = model.requests[1]["tool_results"][0]["content"]["problems"]
    assert "generate_network" in first[0] and "assemble_terraform" in first[0]
    second = model.requests[3]["tool_results"][0]["content"]["problems"]
    assert second == ["call these tools before submitting: assemble_terraform"]
    assert run.ok and len(run.rejected_submissions) == 2


def test_assemble_needs_every_generation_tool_first(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir())
    model = ScriptedModel([
        [use("generate_network", {}), use("assemble_terraform", {})],
        [text("ok")], [text("ok")],
    ])  # fmt: skip
    with pytest.raises(AgentError):
        run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    assemble = model.requests[1]["tool_results"][1]
    assert assemble["status"] == "error" and "generate_compute" in assemble["content"]["message"]
    assert store.list("terraform") == []


def test_outcome_must_match_what_assembly_did(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir())
    model = ScriptedModel([
        ALL_TOOLS,
        [use("assemble_terraform", {})],
        [use("submit_generation", {"outcome": "blocked", "summary": "x", "blocking": [
            {"problem_ids": ["network-1"], "fix_by": "engine", "explanation": "x"}]})],
        [use("submit_generation", {"outcome": "generated", "summary": "ok", "blocking": []})],
    ])  # fmt: skip
    run = run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    problems = run.rejected_submissions[0]
    assert any("so it is 'generated'" in p for p in problems)


def test_blocked_generation_explains_every_blocking_problem(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir(without=("kms_data",)))

    def partial(messages):
        ids = blocking_ids(messages)
        return [use("submit_generation", {"outcome": "blocked", "summary": "Blocked.",
                    "blocking": [{"problem_ids": ids[:1], "fix_by": "requirements",
                                  "explanation": "No data key."}]})]  # fmt: skip

    def complete(messages):
        ids = sorted(set(blocking_ids(messages)))
        return [
            use(
                "submit_generation",
                {
                    "outcome": "blocked",
                    "summary": "Blocked.",
                    "blocking": [
                        {
                            "problem_ids": ids,
                            "fix_by": "requirements",
                            "explanation": "No KMS key encrypts the data tier.",
                        }
                    ],
                },
            )
        ]

    model = ScriptedModel([ALL_TOOLS, [use("assemble_terraform", {})], partial, complete])
    run = run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)

    assert run.output["outcome"] == "blocked"
    assert "explain these problems too" in run.rejected_submissions[0][-1]
    assembled = model.requests[2]["tool_results"][0]["content"]
    assert assembled["ok"] is False and assembled["problems"][0]["id"] == "assembly-1"
    assert store.list("terraform") == []
    report = store.read_json(report_key(1))
    assert report["folder"] is None
    assert {"database-1", "storage-1", "compute-1", "assembly-1"} <= set(
        report["blocking_problems"]
    )


def test_unknown_or_repeated_problem_ids_are_rejected(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir(without=("kms_data",)))

    def bad(messages):
        ids = sorted(set(blocking_ids(messages)))
        return [use("submit_generation", {"outcome": "blocked", "summary": "x", "blocking": [
            {"problem_ids": ids, "fix_by": "requirements", "explanation": "x"},
            {"problem_ids": [ids[0], "network-9"], "fix_by": "engine", "explanation": "x"},
        ]})]  # fmt: skip

    model = ScriptedModel([ALL_TOOLS, [use("assemble_terraform", {})], bad, bad, bad])
    with pytest.raises(AgentError) as e:
        run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=model)
    problems = e.value.run.rejected_submissions[0]
    assert any("already explained in blocking/0" in p for p in problems)
    assert any("'network-9' is not a blocking problem id" in p for p in problems)
    assert store.exists("runs/generation-1.json")


def test_an_attempt_folder_is_never_reused(tmp_path, registry):
    store = make_store(tmp_path, enriched_ir())
    store.write_text("terraform/attempt-1/main.tf", "# earlier\n")
    with pytest.raises(ValueError, match="already exists"):
        run_generation(store, registry=registry, context=CONTEXT, attempt=1, model=None)
    with pytest.raises(ValueError, match="attempt must be"):
        run_generation(store, registry=registry, context=CONTEXT, attempt=4, model=None)
