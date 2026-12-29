"""Agent 4, Terraform Generation (DESIGN.md §8.2, §9).

Reads ir/enriched.json, analysis/dependencies.json and analysis/standards.json, and produces one
attempt's Terraform folder, terraform/attempt-<n>/, with the 7 tools: the six generation tools
and Assembly. The tools run on the job's enriched IR as stored: the model chooses when to call
them, never what they read, so the Terraform is exactly what the deterministic tools make.

Claude's part is the judgement around the tools: it reads their decisions and warnings, and,
if generation is blocked, explains each blocking problem and names who must fix it:

    requirements  the enriched IR lacks something the agents add (a key, a role, a subnet)
    engineer      the design itself must change (the reviewed IR, i.e. the diagram)
    engine        a defect in the engine's tools or modules

Code checks the answer before it is accepted:
- every generation tool and assemble_terraform was called;
- the outcome matches what happened ("generated" only if Assembly wrote the folder);
- when blocked, every blocking problem (by id) is explained exactly once.

    run = run_generation(store, registry=registry, context=context, attempt=1)

Writes terraform/attempt-<n>/ (when generated) and analysis/generation/attempt-<n>.json.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from agents.artifacts import ArtifactError, ArtifactStore
from agents.base import AgentError, AgentRun, record_run, run_agent
from agents.requirements import DEPENDENCIES_KEY, ENRICHED_KEY
from agents.settings import AgentSettings
from agents.standards import OUTPUT_KEY as STANDARDS_KEY
from agents.standards import load_enriched
from agents.tools import SubmitTool, ToolFailure, data_block, make_tool
from tools.assembly import ASSEMBLY_SPEC, AssemblyError, assemble
from tools.generation import (
    GENERATION_TOOL_SPECS,
    TOOLS,
    GenerationContext,
    GenerationError,
    run_tool,
)
from tools.registry import Registry

FIX_BY = ["requirements", "engineer", "engine"]
TOOL_NAMES = [f"generate_{name}" for name in TOOLS]
MAX_ATTEMPTS = 3


def folder(attempt: int) -> str:
    return f"terraform/attempt-{attempt}"


def report_key(attempt: int) -> str:
    return f"analysis/generation/attempt-{attempt}.json"


def ir_sha256(store: ArtifactStore) -> str:
    """SHA-256 of the stored enriched IR: two attempts from the same IR give the same Terraform."""
    return hashlib.sha256(store.read_text(ENRICHED_KEY).encode("utf-8")).hexdigest()


_text = {"type": "string", "minLength": 1, "maxLength": 1500}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "summary"],
    "properties": {
        "outcome": {"enum": ["generated", "blocked"]},
        "summary": {**_text, "description": "For the approver: what was generated, the notable "
                    "decisions and warnings, and the risks from the standards report."},
        "blocking": {
            "type": "array", "maxItems": 50,
            "description": "Empty when generated. Otherwise every blocking problem, by id.",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["problem_ids", "fix_by", "explanation"],
                "properties": {
                    "problem_ids": {"type": "array", "minItems": 1,
                                    "items": {"type": "string"}},
                    "fix_by": {"enum": FIX_BY},
                    "explanation": _text,
                },
            },
        },
    },
}  # fmt: skip

SYSTEM_PROMPT = """\
You are the Terraform Generation agent of an engine that turns AWS architecture diagrams into
Terraform built only from approved modules. You receive the enriched Architecture IR, the
dependency analysis and the standards report. You produce the Terraform with your tools:

- generate_network, generate_compute, generate_storage, generate_database, generate_security,
  generate_observability: each turns its part of the IR into approved-module calls, already
  validated against the module's contract. They read the job's IR themselves; they take no input
  and are deterministic.
- assemble_terraform: joins the calls into the Terraform folder. It refuses, with every reason,
  if a tool reported a blocking problem or the calls don't fit together.

Work in this order: call all six generation tools, read their decisions, warnings and problems,
then call assemble_terraform. Call each tool once; calling again gives the same answer.

Then call submit_generation once:
- outcome "generated" if assemble_terraform wrote the folder, else "blocked";
- a short summary for the engineer who approves the Terraform: what was generated, the decisions
  that matter, every warning, and the risks from the standards report;
- when blocked, explain every blocking problem (by its id, several ids per entry if they share a
  cause) and say who must fix it: "requirements" when the enriched IR lacks a supporting
  resource the agents add (a key, role, security group, subnet, log group), "engineer" when the
  design itself must change (what was drawn), "engine" when it looks like a defect in the tools
  or modules. Don't guess beyond what the problems say.

The summary is read by the engineer who approves the Terraform, so state only facts from the IR
and the tools: never say a reviewer agreed to, answered or accepted something unless a question
in the IR has that answer. A question without an answer is undecided: say it is open."""


@dataclass
class _Session:
    """What the tools did in one run."""

    attempt: int
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    blocking: dict[str, str] = field(default_factory=dict)  # problem id -> text
    files: dict[str, str] | None = None
    assembled: dict[str, Any] | None = None


def _tools(
    store: ArtifactStore,
    ir: dict[str, Any],
    session: _Session,
    *,
    registry: Registry,
    context: GenerationContext,
) -> list[Any]:
    def generation_tool(name: str):
        def run() -> dict[str, Any]:
            try:
                result = run_tool(name, ir, registry=registry, context=context)
            except GenerationError as e:
                raise ToolFailure(str(e)) from None
            for n, p in enumerate(result["problems"]):
                p["id"] = f"{name}-{n + 1}"
                if p["severity"] == "blocking":
                    session.blocking[p["id"]] = f"generate_{name}: {p['resource']}: {p['message']}"
            session.results[name] = result
            return result

        return run

    def assemble_terraform() -> dict[str, Any]:
        missing = [f"generate_{t}" for t in TOOLS if t not in session.results]
        if missing:
            raise ToolFailure(f"call these first: {', '.join(missing)}")
        if session.assembled is not None:
            return session.assembled
        results = {t: session.results[t] for t in TOOLS}
        try:
            files = assemble(results, ir, registry=registry)
        except AssemblyError as e:
            problems = []
            for n, text in enumerate(e.problems):
                pid = f"assembly-{n + 1}"
                session.blocking[pid] = f"assemble_terraform: {text}"
                problems.append({"id": pid, "message": text})
            session.assembled = {"ok": False, "problems": problems}
            return session.assembled
        prefix = folder(session.attempt)
        try:
            for name, text in files.items():
                store.write_text(f"{prefix}/{name}", text)
        except ArtifactError as e:
            raise ToolFailure(f"can't write {prefix}: {e}") from None
        evidence = json.loads(files["generation.json"])
        session.files = files
        session.assembled = {
            "ok": True,
            "folder": prefix,
            "files": sorted(files),
            "module_blocks": len(evidence["modules"]),
            "build_order": [m["key"] for m in evidence["modules"]],
            "variables": evidence["variables"],
            "warnings": evidence["warnings"],
        }
        return session.assembled

    tools = [
        make_tool(spec["name"], spec["description"], spec["input_schema"],
                  generation_tool(spec["name"].removeprefix("generate_")))
        for spec in GENERATION_TOOL_SPECS
    ]  # fmt: skip
    tools.append(make_tool(ASSEMBLY_SPEC["name"], ASSEMBLY_SPEC["description"],
                           ASSEMBLY_SPEC["input_schema"], assemble_terraform))  # fmt: skip
    return tools


def _check(session: _Session):
    def check(answer: dict[str, Any]) -> list[str]:
        problems = []
        missing = [f"generate_{t}" for t in TOOLS if t not in session.results]
        if session.assembled is None:
            missing.append("assemble_terraform")
        if missing:
            return [f"call these tools before submitting: {', '.join(missing)}"]
        generated = session.files is not None
        if answer["outcome"] == "generated" and not generated:
            problems.append("outcome: assemble_terraform refused, so the outcome is 'blocked'")
        if answer["outcome"] == "blocked" and generated:
            problems.append("outcome: assemble_terraform wrote the folder, so it is 'generated'")
        if generated:
            if answer.get("blocking"):
                problems.append("blocking: must be empty when the Terraform was generated")
            return problems
        seen: dict[str, int] = {}
        for n, item in enumerate(answer.get("blocking", [])):
            for pid in item["problem_ids"]:
                if pid not in session.blocking:
                    problems.append(f"blocking/{n}: {pid!r} is not a blocking problem id")
                elif pid in seen:
                    problems.append(f"blocking/{n}: {pid} is already explained in "
                                    f"blocking/{seen[pid]}")  # fmt: skip
                else:
                    seen[pid] = n
        left = sorted(set(session.blocking) - set(seen))
        if left:
            problems.append(f"blocking: explain these problems too: {', '.join(left)}")
        return problems

    return check


def prompt_for(ir: dict[str, Any], dependencies: dict[str, Any], standards: dict | None) -> str:
    deps = {k: dependencies.get(k) for k in ("build_order", "decisions", "warnings", "variables")}
    risks = {"summary": standards.get("summary"), "risks": standards.get("risks", [])} \
        if standards else {"note": "no standards report"}  # fmt: skip
    return (
        "Generate the Terraform for this design.\n\n"
        + data_block("enriched_ir", ir) + "\n\n"
        + data_block("dependencies", deps) + "\n\n"
        + data_block("standards", risks)
    )  # fmt: skip


def run_generation(
    store: ArtifactStore,
    *,
    registry: Registry,
    context: GenerationContext,
    attempt: int,
    settings: AgentSettings | None = None,
    model: Any = None,
) -> AgentRun:
    """Run the agent for one attempt. Writes terraform/attempt-<n>/ (if generated) and
    analysis/generation/attempt-<n>.json; the answer is in run.output. A blocked generation is a
    normal outcome; AgentError (after recording the run) means no answer was accepted."""
    if not 1 <= attempt <= MAX_ATTEMPTS:
        raise ValueError(f"attempt must be 1-{MAX_ATTEMPTS}")
    if store.list(folder(attempt)):
        raise ValueError(f"{folder(attempt)} already exists")
    ir = load_enriched(store)
    dependencies = store.read_json(DEPENDENCIES_KEY)
    standards = store.read_json(STANDARDS_KEY) if store.exists(STANDARDS_KEY) else None
    session = _Session(attempt)
    try:
        run = run_agent(
            settings=settings or AgentSettings.for_agent("generation"),
            system_prompt=SYSTEM_PROMPT,
            prompt=prompt_for(ir, dependencies, standards),
            submit=SubmitTool(
                "submit_generation",
                "Submit the outcome, a summary for the approver and, if blocked, who must fix "
                "each blocking problem (once).",
                SCHEMA,
                check=_check(session),
            ),
            tools=_tools(store, ir, session, registry=registry, context=context),
            model=model,
        )
    except AgentError as e:
        record_run(store, e.run)
        raise
    run.output.setdefault("blocking", [])  # optional in the answer; always in the record
    store.write_json(report_key(attempt), {
        "attempt": attempt,
        **run.output,
        "ir_sha256": ir_sha256(store),
        "folder": folder(attempt) if session.files is not None else None,
        "blocking_problems": session.blocking,
        "warnings": [
            {"tool": t, **p} for t, r in session.results.items()
            for p in r["problems"] if p["severity"] == "warning"
        ],
    })  # fmt: skip
    record_run(store, run)
    return run
