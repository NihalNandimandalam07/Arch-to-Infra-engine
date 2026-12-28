#!/usr/bin/env python3
"""run_job: run the AI orchestrator and the four agents on a reviewed IR, on your machine.

    uv run scripts/run_job.py --ir src/ir/examples/three_tier_web_reviewed.json --plan

The orchestrator (Claude) runs the Architecture, Requirements, Standards and Generation agents,
then checks the Terraform: `terraform init` and `validate`, and with --plan also `terraform plan`
and the security policies on the plan. A failed attempt is repaired up to 3 attempts in total.
Everything is written to build/jobs/<job_id>/ (the job's artifacts):

    ir/reviewed.json, ir/enriched.json            the input and the enriched IR
    analysis/*.json                               the agents' analyses
    terraform/attempt-<n>/                        each attempt's Terraform
    validation/attempt-<n>/report.json            each attempt's checks (and plan.json)
    runs/*.json, runs/job.json                    every agent run, and the job report

Options you'll use most:
    --plan                          also run terraform plan and the policies (reads AWS only)
    --certificate-arn ARN           the ACM certificate for HTTPS listeners (else a placeholder
                                    is used for the plan, and the report says so)
    --registry-bucket / --registry-file, --account, --alarm-topic, --pin: as in generate.py
    --kb-id ID                      offer kb_search to the Requirements agent (default $A2I_KB_ID)
    --replace                       start the job again (clears build/jobs/<job_id>/)

Exit status: 0 succeeded, 1 needs attention, 2 failed.

It calls Claude on Bedrock (cost: roughly a dollar or two per job) and reads AWS. It creates
nothing. With `aws login` sessions, export the credentials first:
    eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agents.artifacts import ARTIFACT_PREFIXES, LocalArtifactStore  # noqa: E402
from agents.orchestrator import JobConfig, run_job  # noqa: E402
from generate import PLUGIN_CACHE, _load_registry, _pins, _session_account  # noqa: E402
from ir.validate import IRValidationError, check_ir  # noqa: E402
from tools.generation import GenerationContext, GenerationError  # noqa: E402

JOBS = ROOT / "build" / "jobs"
EXIT = {"succeeded": 0, "needs_attention": 1, "failed": 2}


def _say(text: str = "", indent: int = 0) -> None:
    pad = " " * indent
    print(textwrap.fill(text, 100, initial_indent=pad, subsequent_indent=pad + "  ") if text
          else "")  # fmt: skip


def _load_ir(path: Path) -> dict:
    try:
        ir = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"no such file: {path}") from None
    except json.JSONDecodeError as e:
        raise SystemExit(f"{path} is not JSON: {e}") from None
    if not isinstance(ir, dict) or ir.get("stage") != "reviewed":
        raise SystemExit(f"{path} must be a reviewed IR (stage 'reviewed')")
    try:
        check_ir(ir)
    except IRValidationError as e:
        raise SystemExit(f"{path} is not a valid IR: {e}") from None
    return ir


def _job_store(jobs: Path, ir: dict, replace: bool) -> LocalArtifactStore:
    store = LocalArtifactStore(jobs, ir["job_id"])
    if store.path.exists() and any(store.path.iterdir()):
        if not replace:
            raise SystemExit(f"{store.path} already holds this job; use --replace to start again")
        foreign = [p.name for p in store.path.iterdir() if p.name not in ARTIFACT_PREFIXES]
        if foreign:
            raise SystemExit(f"won't clear {store.path}: it also holds {', '.join(foreign)}")
        shutil.rmtree(store.path)
    store.write_json("ir/reviewed.json", ir)
    return store


def _kb(kb_id: str | None, region: str):
    if not kb_id:
        return None
    import boto3

    return kb_id, boto3.client("bedrock-agent-runtime", region_name=region)


def _tokens_in(usage: dict) -> int:
    """Every input token: uncached, read from the prompt cache, and written to it."""
    return int(sum(usage.get(k, 0) for k in ("input_tokens", "cache_read_tokens",
                                              "cache_write_tokens")))  # fmt: skip


def _print_report(report: dict, store: LocalArtifactStore) -> None:
    print("\nagents")
    for r in report["agent_runs"]:
        u = r["usage"]
        state = "ok" if r["ok"] else "FAILED"
        out = u.get("output_tokens", 0)
        print(f"  {r['agent']:<13} {state:<7} {r['seconds']:>6.1f} s  {r['model_calls']:>2} "
              f"model call(s)  {_tokens_in(u):>8,} in  {out:>6,} out")  # fmt: skip
    t = report["totals"]
    out = int(t.get("output_tokens", 0))
    print(f"  {'total':<13} {'':<7} {t['seconds']:>6.1f} s  {int(t['model_calls']):>2} "
          f"model call(s)  {_tokens_in(t):>8,} in  {out:>6,} out")  # fmt: skip
    print("\nattempts")
    for a in report["attempts"]:
        verdict = "passed" if a["passed"] else (
            f"failed ({', '.join(a['error_categories'])}, {a['errors']} error(s))"
            if a["outcome"] == "generated" else a["outcome"])  # fmt: skip
        print(f"  {a['n']}  {a['outcome']:<10} {verdict}")
        if a["placeholders"]:
            _say(f"plan used placeholder values for: {', '.join(a['placeholders'])}", 5)
    if not report["attempts"]:
        print("  none")
    if report["errors"]:
        print("\nerrors")
        for e in report["errors"]:
            _say(f"- {e}", 2)
    print(f"\nstatus: {report['status'].upper()}\n")
    for paragraph in report["summary"].split("\n"):
        _say(paragraph.strip(), 2)
    if report["next_steps"]:
        print("\nnext steps")
        for s in report["next_steps"]:
            _say(f"- {s}", 2)
    print(f"\nartifacts: {store.path}/  (job report: runs/job.json)")


def run(a: argparse.Namespace) -> int:
    ir = _load_ir(Path(a.ir))
    registry, registry_where = _load_registry(a)
    account = a.account or _session_account(a.aws_region)
    try:
        context = GenerationContext(account, certificate_arn=a.certificate_arn,
                                    alarm_topic_arns=tuple(a.alarm_topic),
                                    module_versions=_pins(a.pin))  # fmt: skip
    except GenerationError as e:
        raise SystemExit(f"error: {e}") from None
    store = _job_store(Path(a.jobs_dir), ir, a.replace)
    config = JobConfig(
        registry=registry, context=context, kb=_kb(a.kb_id, a.aws_region), plan=a.plan,
        plugin_cache=PLUGIN_CACHE,
    )  # fmt: skip
    print(f"job       {store.job_id} ({ir['deployment']['environment']}, "
          f"{len(ir['resources'])} resources drawn)")  # fmt: skip
    print(f"registry  {registry_where} ({len(registry.modules())} modules)")
    print(f"account   {account}")
    print(
        "checks    terraform init + validate"
        + (" + plan + policies" if a.plan else "  (add --plan for plan + policies)")
    )
    print(f"artifacts {store.path}/\n")

    start = time.monotonic()

    def progress(message: str) -> None:
        print(f"  [{time.monotonic() - start:6.0f} s] {message}", flush=True)

    result = run_job(store, config, progress=progress)
    _print_report(result.report, store)
    return EXIT[result.status]


def main(argv: list[str] | None = None) -> int:
    first_line = (__doc__ or "run_job").strip().splitlines()[0]
    r = argparse.ArgumentParser(prog="run_job", description=first_line,
                                formatter_class=argparse.RawTextHelpFormatter)  # fmt: skip
    r.add_argument("--ir", required=True, help="the reviewed IR (JSON)")
    r.add_argument("--plan", action="store_true", help="also run terraform plan and the policies")
    r.add_argument("--account", help="12-digit account the Terraform is for (default: session's)")
    src = r.add_mutually_exclusive_group()
    src.add_argument("--registry-bucket", help="registry bucket (default $A2I_REGISTRY_BUCKET)")
    src.add_argument("--registry-file", help="a local registry/index.json instead of S3")
    r.add_argument("--certificate-arn", help="ACM certificate for HTTPS listeners")
    r.add_argument("--alarm-topic", action="append", default=[], metavar="ARN")
    r.add_argument("--pin", action="append", default=[], metavar="MODULE=VERSION")
    r.add_argument("--kb-id", default=os.environ.get("A2I_KB_ID"), help="knowledge base id")
    r.add_argument("--jobs-dir", default=str(JOBS), help="where jobs are kept (build/jobs)")
    r.add_argument("--replace", action="store_true", help="start the job again")
    r.add_argument("--aws-region", default=os.environ.get("AWS_REGION", "us-east-1"))
    a = r.parse_args(argv)
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
