"""The Central AI Orchestrator (DESIGN.md §8.1): one job, from the reviewed IR to checked Terraform.

Claude runs the job with the agents as its tools ("agents as tools"):

    run_architecture_agent   agent 1 -> analysis/architecture.json
    run_requirements_agent   agent 2 -> ir/enriched.json, analysis/dependencies.json
    run_standards_agent      agent 3 -> analysis/standards.json
    run_generation_agent     agent 4 -> terraform/attempt-<n>/
    validate_terraform       init + validate (+ plan + the policies) -> validation/attempt-<n>/
    read_artifact, list_artifacts   read-only view of the job
    submit_job_report        the outcome, which ends the run

Claude decides what to run next and, when an attempt fails, whether a repair can work and what
the Requirements agent should change. Code enforces the rules it may not break:
- the order: each agent needs the outputs of the ones before it;
- Standards re-checks after every change of the enriched IR, before Generation runs again;
- at most 3 attempts, and no new attempt from an unchanged enriched IR (the generation tools are
  deterministic: it would give the same Terraform);
- an attempt must be validated before the next one;
- the reported status must match what happened ("succeeded" only if the last attempt passed).

Its tools run one at a time. It never edits files: every artifact is written by an agent or by
the validation step. Earlier versions of re-run outputs are kept under ir/history/ and
analysis/history/, and every attempt has its own folders, so the whole job is evidence.

    result = run_job(store, JobConfig(registry=registry, context=context, plan=True))
    result.status            # succeeded | needs_attention | failed
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agents import generation as gen
from agents.architecture import OUTPUT_KEY as ARCHITECTURE_KEY
from agents.architecture import run_architecture
from agents.artifacts import ARTIFACT_PREFIXES, ArtifactStore, artifact_tools
from agents.base import AgentError, AgentRun, record_run, run_agent
from agents.requirements import DEPENDENCIES_KEY, ENRICHED_KEY, run_requirements
from agents.settings import AgentSettings
from agents.standards import OUTPUT_KEY as STANDARDS_KEY
from agents.standards import run_standards
from agents.tools import SubmitTool, ToolFailure, data_block, make_tool
from tools.generation import GenerationContext
from tools.policies import PolicyLibrary
from tools.registry import Registry
from tools.validation import ValidationReport, plan_variables, validate_attempt

REPORT_KEY = "runs/job.json"
STATUSES = ["succeeded", "needs_attention", "failed"]
MAX_RUNS = {"architecture": 2, "requirements": 4, "standards": 4, "generation": 3}
MAX_FEEDBACK = 40  # error lines passed to a re-run agent


@dataclass
class JobConfig:
    """What the job runs with (from the command line or, in step 6, the workflow)."""

    registry: Registry
    context: GenerationContext
    kb: tuple[str, Any] | None = None
    library: PolicyLibrary | None = None
    plan: bool = False  # also run terraform plan and the policies on the plan
    variables: dict[str, str] = field(default_factory=dict)  # Terraform variable values for plan
    plugin_cache: Path | None = None
    max_attempts: int = gen.MAX_ATTEMPTS


@dataclass
class Attempt:
    n: int
    ir_sha256: str
    outcome: str  # generated | blocked | failed (the agent gave no answer)
    blocking: list[dict[str, Any]] = field(default_factory=list)
    blocking_problems: dict[str, str] = field(default_factory=dict)
    validation: dict[str, Any] | None = None  # report.json, once validated
    placeholders: dict[str, str] = field(default_factory=dict)  # used for its plan

    @property
    def passed(self) -> bool:
        return bool(self.validation and self.validation["passed"])

    @property
    def failed(self) -> bool:
        return self.outcome != "generated" or (
            self.validation is not None and not self.validation["passed"]
        )


Runner = Callable[..., AgentRun]
Validator = Callable[..., ValidationReport]  # (store, attempt, *, plan, variables, ...)


def local_validator(store: Any, attempt: int, **kwargs: Any) -> ValidationReport:
    """Validation on this machine, in the job folder of a LocalArtifactStore (run_job.py).
    In AWS the validator runs the same checks in CodeBuild (validation.client)."""
    return validate_attempt(store.path / gen.folder(attempt),
                            store.path / f"validation/attempt-{attempt}", **kwargs)  # fmt: skip


class Job:
    """The code side of the orchestrator: runs what Claude asks for, if the rules allow it."""

    def __init__(
        self,
        store: ArtifactStore,
        config: JobConfig,
        *,
        models: dict[str, Any] | None = None,
        runners: dict[str, Runner] | None = None,
        validator: Validator | None = None,
        progress: Callable[[str], None] | None = None,
    ):
        self.store = store
        self.config = config
        self.models = models or {}
        self.runners = {**self._default_runners(), **(runners or {})}
        self.validator = validator or local_validator
        self.progress = progress or (lambda _: None)
        self.runs: list[AgentRun] = []
        self.attempts: list[Attempt] = []
        self.events: list[dict[str, Any]] = []
        self.errors: list[str] = []  # agents that gave no answer, tools that couldn't run
        self.environment_error = False
        self.architecture_ok = False
        self.requirements_seq = 0  # successful Requirements runs (each is a new enriched IR)
        self.requirements_after_attempt = 0  # attempts that existed at the last Requirements run
        self.standards_for = 0  # the requirements_seq Standards last checked
        # Facts missing from the reviewed IR that only the engineer can supply (from the
        # Requirements agent's dry run). While any remain, nothing more can be built.
        self.blocked_by_engineer: list[str] = []

    # ---- running the agents ------------------------------------------------------------------

    def _default_runners(self) -> dict[str, Runner]:
        c = self.config
        return {
            "architecture": lambda store, **kw: run_architecture(store, **kw),
            "requirements": lambda store, **kw: run_requirements(
                store, registry=c.registry, context=c.context, kb=c.kb, **kw),
            "standards": lambda store, **kw: run_standards(
                store, registry=c.registry, library=c.library, **kw),
            "generation": lambda store, **kw: gen.run_generation(
                store, registry=c.registry, context=c.context, **kw),
        }  # fmt: skip

    def _event(self, tool: str, ok: bool, reason: str, **detail: Any) -> None:
        self.events.append({"tool": tool, "ok": ok, "reason": reason, **detail,
                            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # fmt: skip

    def _run(self, agent: str, reason: str, **kwargs: Any) -> AgentRun:
        used = sum(r.agent == agent for r in self.runs)
        if used >= MAX_RUNS[agent]:
            raise ToolFailure(f"the {agent} agent has already run {used} times (the limit)")
        self.progress(f"{agent} agent: running ({reason})")
        try:
            run = self.runners[agent](self.store, model=self.models.get(agent), **kwargs)
        except AgentError as e:
            self.runs.append(e.run)
            self.errors.append(f"{agent} agent: {e.run.error}")
            self._event(f"run_{agent}_agent", False, reason, error=e.run.error)
            self.progress(f"{agent} agent: FAILED ({e.run.error})")
            raise ToolFailure(f"the {agent} agent gave no accepted answer: {e.run.error}") from None
        except Exception as e:  # its inputs are missing or invalid, AWS unreachable, ...
            self.errors.append(f"{agent} agent: {type(e).__name__}: {e}")
            self._event(f"run_{agent}_agent", False, reason, error=str(e))
            self.progress(f"{agent} agent: FAILED ({type(e).__name__}: {e})")
            raise ToolFailure(f"the {agent} agent couldn't run: {type(e).__name__}: {e}") from None
        self.runs.append(run)
        self._event(f"run_{agent}_agent", True, reason, seconds=run.seconds)
        self.progress(f"{agent} agent: done in {run.seconds} s")
        return run

    def _keep(self, key: str, folder: str, n: int) -> None:
        """Copy an output to its history folder, so a re-run never loses the earlier version."""
        name = key.rsplit("/", 1)[1].removesuffix(".json")
        self.store.write_text(f"{folder}/{name}-{n}.json", self.store.read_text(key),
                              overwrite=True)  # fmt: skip

    @property
    def last(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    def _repair_feedback(self, policy_only: bool = False) -> list[str]:
        last = self.last
        if last is None or not last.failed:
            return []
        if last.validation is not None:
            lines = [_short(e) for e in last.validation["errors"]
                     if not policy_only or e["category"] == "policy"]  # fmt: skip
        elif policy_only:
            lines = []
        else:
            lines = [f"{pid}: {text}" for pid, text in last.blocking_problems.items()]
            lines += [f"generation agent ({b['fix_by']} to fix): {b['explanation']}"
                      for b in last.blocking]  # fmt: skip
        return lines[:MAX_FEEDBACK]

    # ---- the tools -----------------------------------------------------------------------------

    def run_architecture_agent(self, reason: str) -> dict[str, Any]:
        if self.architecture_ok:
            raise ToolFailure("the architecture analysis is done; it doesn't change in a repair")
        self._run("architecture", reason, overwrite=True)
        self.architecture_ok = True
        a = self.store.read_json(ARCHITECTURE_KEY)
        return {"ok": True, "pattern": a["pattern"], "summary": a["summary"],
                "tiers": [t["name"] for t in a["tiers"]], "concerns": a["concerns"]}  # fmt: skip

    def _refuse_if_blocked(self) -> None:
        if self.blocked_by_engineer:
            raise ToolFailure(
                "the reviewed IR lacks facts only the engineer can supply (blocked_by_engineer); "
                "no agent can fix them. Submit the job report with status needs_attention."
            )

    def run_requirements_agent(self, reason: str, guidance: str = "") -> dict[str, Any]:
        if not self.architecture_ok:
            raise ToolFailure("run the architecture agent first")
        self._refuse_if_blocked()
        feedback = []
        if self.requirements_seq:
            last = self.last
            if last is None or not last.failed:
                raise ToolFailure("the enriched IR exists; Requirements re-runs only to repair a "
                                  "failed attempt")  # fmt: skip
            if self.requirements_after_attempt == len(self.attempts):
                raise ToolFailure("Requirements already ran after the last attempt; run "
                                  "standards and generation next")  # fmt: skip
            feedback = self._repair_feedback()
            if guidance.strip():
                feedback.append(f"orchestrator guidance: {guidance.strip()}")
        run = self._run("requirements", reason, overwrite=True, feedback=feedback or None)
        self.requirements_seq += 1
        self.requirements_after_attempt = len(self.attempts)
        self._keep(ENRICHED_KEY, "ir/history", self.requirements_seq)
        self._keep(DEPENDENCIES_KEY, "analysis/history", self.requirements_seq)
        enriched = self.store.read_json(ENRICHED_KEY)
        dependencies = self.store.read_json(DEPENDENCIES_KEY)
        self.blocked_by_engineer = list(dependencies.get("blocked_by_engineer", []))
        inferred = [r for r in enriched["resources"] if r.get("origin") == "inferred"]
        return {
            "ok": True,
            "enriched_ir_version": self.requirements_seq,
            "inferred_resources": len(inferred),
            # Unanswered means nobody has decided: the report must not say it was accepted.
            "open_questions": [{"id": q["id"], "text": q["text"]}
                               for q in enriched["questions"] if q.get("answer") is None],
            "answered_questions": [{"id": q["id"], "text": q["text"], "answer": q["answer"],
                                    "answered_by": q.get("answered_by")}
                                   for q in enriched["questions"]
                                   if q.get("answer") is not None],
            "notes": run.output.get("notes", []),
            "repair_feedback_given": len(feedback),
            **({"blocked_by_engineer": self.blocked_by_engineer,
                "next": "submit_job_report with status needs_attention: list these for the "
                        "engineer"} if self.blocked_by_engineer else {}),
        }  # fmt: skip

    def run_standards_agent(self, reason: str) -> dict[str, Any]:
        if not self.requirements_seq:
            raise ToolFailure("run the requirements agent first")
        self._refuse_if_blocked()
        if self.standards_for == self.requirements_seq:
            raise ToolFailure("the standards report already matches the current enriched IR")
        feedback = self._repair_feedback(policy_only=True)
        self._run("standards", reason, overwrite=True, feedback=feedback or None)
        self.standards_for = self.requirements_seq
        self._keep(STANDARDS_KEY, "analysis/history", self.requirements_seq)
        s = self.store.read_json(STANDARDS_KEY)
        counts: dict[str, int] = {}
        for f in s["findings"]:
            counts[f["status"]] = counts.get(f["status"], 0) + 1
        return {"ok": True, "findings": counts, "summary": s["summary"],
                "risks": [{k: r[k] for k in ("id", "policy_id", "severity", "resource_ids",
                                             "description")} for r in s["risks"]]}  # fmt: skip

    def run_generation_agent(self, reason: str) -> dict[str, Any]:
        self._refuse_if_blocked()
        if not self.requirements_seq or self.standards_for != self.requirements_seq:
            raise ToolFailure("run the standards agent on the current enriched IR first")
        last = self.last
        if last is not None:
            if last.passed:
                raise ToolFailure(f"attempt {last.n} passed every check; submit the job report")
            if last.outcome == "generated" and last.validation is None:
                raise ToolFailure(f"validate attempt {last.n} first")
        if len(self.attempts) >= self.config.max_attempts:
            raise ToolFailure(f"all {self.config.max_attempts} attempts are used")
        sha = gen.ir_sha256(self.store)
        same = [a.n for a in self.attempts if a.outcome != "failed" and a.ir_sha256 == sha]
        if same:
            raise ToolFailure(
                f"the enriched IR is unchanged since attempt {same[-1]}: generation is "
                "deterministic, so it would give the same Terraform. Repair through the "
                "requirements agent first, or stop."
            )
        n = len(self.attempts) + 1
        try:
            run = self._run("generation", reason, attempt=n)
        except ToolFailure:
            self.attempts.append(Attempt(n, sha, "failed"))
            raise
        out = run.output
        report = self.store.read_json(gen.report_key(n))
        attempt = Attempt(n, sha, out["outcome"], out["blocking"], report["blocking_problems"])
        self.attempts.append(attempt)
        result: dict[str, Any] = {"ok": True, "attempt": n, "outcome": out["outcome"],
                                  "summary": out["summary"],
                                  "warnings": len(report["warnings"])}  # fmt: skip
        if out["outcome"] == "blocked":
            result["blocking"] = out["blocking"]
        else:
            result["next"] = "validate_terraform"
        return result

    def validate_terraform(self) -> dict[str, Any]:
        last = self.last
        if last is None or last.outcome != "generated":
            raise ToolFailure("there is no generated attempt to validate")
        if last.validation is not None:
            raise ToolFailure(f"attempt {last.n} is already validated")
        c = self.config
        self.progress(f"validation: attempt {last.n}" + (" (with plan and policies)" if c.plan
                                                          else ""))  # fmt: skip
        values: dict[str, str] = {}
        missing: list[str] = []
        if c.plan:  # a value for each variable this attempt declares (placeholders if needed)
            names = self.store.read_json(f"{gen.folder(last.n)}/generation.json")["variables"]
            region = self.store.read_json(ENRICHED_KEY)["deployment"]["region"]
            values, last.placeholders, missing = plan_variables(
                names, c.variables, account=c.context.account_id, region=region
            )
        try:
            report = self.validator(
                self.store, last.n, plan=c.plan, variables=values,
                placeholders=last.placeholders, plugin_cache=c.plugin_cache,
            )  # fmt: skip
        except Exception as e:
            self.errors.append(f"validation: {type(e).__name__}: {e}")
            self.environment_error = True
            raise ToolFailure(f"validation couldn't run: {type(e).__name__}: {e}") from None
        last.validation = report.to_dict()
        if "environment" in report.categories:
            self.environment_error = True
        self._event("validate_terraform", report.passed, f"attempt {last.n}",
                    categories=report.categories)  # fmt: skip
        self.progress(f"validation: {'passed' if report.passed else 'FAILED'} "
                      f"({', '.join(report.categories) or 'no errors'})")  # fmt: skip
        return {
            "attempt": last.n,
            "passed": report.passed,
            "plan_checked": c.plan,
            "steps": [{k: s[k] for k in ("step", "ok")} for s in report.steps],
            "error_categories": report.categories,
            "errors": [_short(asdict(e)) for e in report.errors][:MAX_FEEDBACK],
            "warnings": [w["message"] for w in report.warnings][:20],
            "placeholder_values": last.placeholders,
            "variables_without_value": missing,
            "attempts_left": c.max_attempts - len(self.attempts),
        }

    # ---- the report ----------------------------------------------------------------------------

    def allowed_statuses(self) -> tuple[list[str], str]:
        """The statuses the job report may claim now, and why."""
        last = self.last
        if last is not None and last.passed:
            return ["succeeded"], f"attempt {last.n} passed every check"
        if self.blocked_by_engineer:
            return ["needs_attention"], "the reviewed IR lacks facts only the engineer can supply"
        stuck = bool(self.errors) or (last is not None and last.failed)
        if not stuck:
            return [], "the job hasn't finished and nothing has failed: continue"
        if self.errors or self.environment_error:
            return ["failed", "needs_attention"], "an agent or a check couldn't run"
        return ["needs_attention"], "the last attempt failed"

    def check_report(self, answer: dict[str, Any]) -> list[str]:
        allowed, why = self.allowed_statuses()
        if not allowed:
            return [f"status: {why}"]
        if answer["status"] not in allowed:
            return [f"status: must be {' or '.join(allowed)} ({why})"]
        return []

    def report(self, status: str, summary: str, next_steps: list[str],
               orchestrator: AgentRun | None) -> dict[str, Any]:  # fmt: skip
        runs = [*self.runs, *([orchestrator] if orchestrator else [])]
        totals: dict[str, float] = {"seconds": 0.0, "model_calls": 0}
        for r in runs:
            totals["model_calls"] += r.model_calls
            for k, v in r.usage.items():
                totals[k] = totals.get(k, 0) + v
        totals["seconds"] = round(sum(r.seconds for r in self.runs), 1)
        return {
            "job_id": self.store.job_id,
            "status": status,
            "summary": summary,
            "next_steps": next_steps,
            "plan_checked": self.config.plan,
            "attempts": [{
                "n": a.n, "outcome": a.outcome, "ir_sha256": a.ir_sha256,
                "folder": gen.folder(a.n) if a.outcome == "generated" else None,
                "passed": a.passed,
                "placeholders": a.placeholders,
                "error_categories": a.validation["categories"] if a.validation else [],
                "errors": len(a.validation["errors"]) if a.validation else 0,
                "blocking": a.blocking,
            } for a in self.attempts],
            "agent_runs": [_run_summary(r) for r in runs],
            "totals": totals,
            "blocked_by_engineer": self.blocked_by_engineer,
            "errors": self.errors,
            "events": self.events,
        }  # fmt: skip

    def tools(self) -> list[Any]:
        reason = {"type": "string", "minLength": 3, "maxLength": 300,
                  "description": "Why you are running it now (for the job record)."}  # fmt: skip
        only_reason = {"type": "object", "properties": {"reason": reason}, "required": ["reason"]}
        return [
            make_tool("run_architecture_agent",
                      "Agent 1: analyse the reviewed IR (pattern, tiers, flows, trust boundaries). "
                      "Runs once per job.", only_reason, self.run_architecture_agent),
            make_tool("run_requirements_agent",
                      "Agent 2: add the supporting resources (security groups, roles, keys, logs, "
                      "alarms, subnets, NAT) and write the enriched IR. In repair it receives the "
                      "last attempt's errors automatically; `guidance` adds what you want changed.",
                      {"type": "object", "required": ["reason"], "properties": {
                          "reason": reason,
                          "guidance": {"type": "string", "maxLength": 1500},
                      }}, self.run_requirements_agent),
            make_tool("run_standards_agent",
                      "Agent 3: check the enriched IR against the security policies; writes the "
                      "findings and the risk register.", only_reason, self.run_standards_agent),
            make_tool("run_generation_agent",
                      "Agent 4: generate the next attempt's Terraform from the enriched IR with "
                      "the 7 deterministic tools. Outcome generated or blocked (with who must "
                      "fix each blocking problem).", only_reason, self.run_generation_agent),
            make_tool("validate_terraform",
                      "Check the last generated attempt: terraform init and validate"
                      + (", terraform plan, and every security policy on the plan"
                         if self.config.plan else "") + ". Returns passed and categorized errors.",
                      {"type": "object", "properties": {}}, self.validate_terraform),
        ]  # fmt: skip


def _short(e: dict[str, Any]) -> str:
    where = e.get("resource") or (f"{e['file']}:{e['line']}" if e.get("file") else "")
    rule = f"{e['rule_id']} " if e.get("rule_id") else ""
    message = " ".join(str(e["message"]).split())[:600]
    return f"[{e['category']}] {e['source']}: {rule}{where + ': ' if where else ''}{message}"


def _run_summary(r: AgentRun) -> dict[str, Any]:
    return {"agent": r.agent, "ok": r.ok, "seconds": r.seconds, "model_calls": r.model_calls,
            "usage": r.usage, "rejected_submissions": len(r.rejected_submissions),
            "repaired_parameters": len(r.repaired_parameters),
            "error": r.error}  # fmt: skip


# ---- the orchestrator agent --------------------------------------------------------------------

REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "summary"],
    "properties": {
        "status": {"enum": STATUSES},
        "summary": {"type": "string", "minLength": 1, "maxLength": 3000,
                    "description": "For the engineer: what was built, the attempts and why they "
                    "failed, the risks to approve."},
        "next_steps": {"type": "array", "maxItems": 10, "default": [],
                       "items": {"type": "string", "minLength": 1, "maxLength": 500}},
    },
}  # fmt: skip

SYSTEM_PROMPT = """\
You are the Central Orchestrator of an engine that turns AWS architecture diagrams into
Terraform built only from approved modules. An engineer has reviewed the architecture (the
reviewed IR). You run the job by calling your tools, one at a time. You never edit files.

The pipeline:
1. run_architecture_agent: analyses the architecture.
2. run_requirements_agent: adds the supporting resources; writes the enriched IR.
3. run_standards_agent: checks the enriched IR against the security policies.
4. run_generation_agent: generates attempt n's Terraform. "blocked" means it couldn't.
5. validate_terraform: checks the attempt. If it passes, the job has succeeded.

When an attempt fails (blocked, or validation errors), decide whether a repair can work:
- The Terraform is made by deterministic tools from the enriched IR, so the only repair is a new
  enriched IR: run_requirements_agent again (it receives the errors; use `guidance` to say what
  to change), then run_standards_agent, run_generation_agent and validate_terraform. There are
  at most 3 attempts.
- Repair what supporting resources can fix: a missing key, role, security group, subnet, log
  group or alarm; a policy violation caused by one of them; blocking problems the generation
  agent says "requirements" must fix.
- Don't repair what the agents can't fix. Environment errors (credentials, network, a missing
  program): stop with status "failed". Problems the generation agent says the "engineer" or the
  "engine" must fix, a violation caused by the drawn design, or errors that point to a defect in
  the tools (invalid HCL from them, an unknown module output): stop with "needs_attention".
- If an agent gives no answer, you may run it once more; if it fails again, stop.
- If run_requirements_agent returns blocked_by_engineer, the reviewed IR lacks facts only the
  engineer can supply (a CIDR, a zone, the database engine...). Stop at once with
  "needs_attention" and list each one, with what the engineer must add, in the next steps.

The tools enforce the order and the limits; if one refuses, read why and adapt. Use
read_artifact or list_artifacts when you need detail beyond what a tool returned.

Finish by calling submit_job_report once: status "succeeded" (the last attempt passed every
check), "needs_attention" (a person must act) or "failed" (something couldn't run); a summary
for the engineer who will approve the Terraform (what was built, every attempt and why it
failed, the risks from the standards report, any placeholder values); and next_steps, the
actions for the engineer (a list, separate from the summary).

The summary is read by the engineer who approves the Terraform, so state only facts you were
given by the tools or the job data:
- Never say a decision was accepted, agreed or approved unless an answered question says so. An
  open question is undecided: list it as a decision for the engineer.
- If alarm_topics_given is 0, no alarm notifies anyone: say so for all alarms, not just one.
- Mark your own judgements and recommendations as such."""


@dataclass
class JobResult:
    status: str
    report: dict[str, Any]
    orchestrator: AgentRun | None


def prompt_for(store: ArtifactStore, config: JobConfig) -> str:
    reviewed = store.read_json("ir/reviewed.json")
    job = {
        "job_id": store.job_id,
        "application": reviewed["deployment"].get("application"),
        "environment": reviewed["deployment"]["environment"],
        "region": reviewed["deployment"]["region"],
        "resources_drawn": len(reviewed["resources"]),
        "links": len(reviewed["links"]),
        "plan_and_policy_check": config.plan,
        "max_attempts": config.max_attempts,
        "certificate_given": config.context.certificate_arn is not None
        or "certificate_arn" in config.variables,
        # No topics: every alarm is created but notifies no one.
        "alarm_topics_given": len(config.context.alarm_topic_arns),
    }
    return "Run this job from the reviewed IR to checked Terraform.\n\n" + data_block("job", job)


def run_job(
    store: ArtifactStore,
    config: JobConfig,
    *,
    settings: AgentSettings | None = None,
    model: Any = None,
    models: dict[str, Any] | None = None,
    runners: dict[str, Runner] | None = None,
    validator: Validator | None = None,
    progress: Callable[[str], None] | None = None,
) -> JobResult:
    """Run the job; writes runs/job.json. Never raises for an agent failure: the status says it.

    model: the orchestrator's model; models: each agent's (tests use ScriptedModel for both);
    runners / validator: stand-ins for the agents and the validation step (tests).
    """
    store.read_json("ir/reviewed.json")  # the job's input must be there
    job = Job(store, config, models=models, runners=runners, validator=validator,
              progress=progress)  # fmt: skip
    submit = SubmitTool(
        "submit_job_report",
        "Submit the job's outcome, a summary for the engineer and the next steps (once).",
        REPORT_SCHEMA,
        check=job.check_report,
    )
    tools = [*job.tools(), *artifact_tools(store, read=ARTIFACT_PREFIXES)]
    orchestrator = None
    try:
        orchestrator = run_agent(
            settings=settings or AgentSettings.for_agent("orchestrator"),
            system_prompt=SYSTEM_PROMPT,
            prompt=prompt_for(store, config),
            submit=submit,
            tools=tools,
            model=model,
            sequential=True,
        )
        answer = orchestrator.output
        status, summary = answer["status"], answer["summary"]
        steps = answer.get("next_steps") or []
    except AgentError as e:
        orchestrator = e.run
        status, summary = "failed", f"The orchestrator gave no report: {e.run.error}"
        steps = ["Read runs/job.json and runs/orchestrator-*.json, then run the job again."]
    record_run(store, orchestrator)
    report = job.report(status, summary, steps, orchestrator)
    store.write_json(REPORT_KEY, report, overwrite=True)
    return JobResult(status, report, orchestrator)
