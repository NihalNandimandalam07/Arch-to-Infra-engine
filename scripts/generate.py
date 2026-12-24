#!/usr/bin/env python3
"""generate: turn an enriched IR into a checked Terraform folder, on your machine.

    uv run scripts/generate.py --ir src/ir/examples/three_tier_web_enriched.json

It loads the module list from the registry bucket, runs the six generation tools and the
Assembly tool, writes the folder (default build/terraform/<job_id>), then runs
`terraform init -backend=false` and `terraform validate` there. Nothing is planned or applied:
AWS is only read (the registry index and the module zips).

Options you'll use most:
    --account 123456789012          the account the Terraform is for (default: your session's)
    --registry-bucket NAME          default $A2I_REGISTRY_BUCKET, else a2i-registry-<your
                                    session's account>-<region>
    --registry-file index.json      use a local copy of registry/index.json instead of S3
    --certificate-arn ARN           the ACM certificate for HTTPS listeners
    --alarm-topic ARN               an SNS topic alarms notify (repeatable)
    --pin data-rds=1.0.0            use a specific module version (repeatable)
    --out DIR [--replace]           where to write; --replace overwrites an earlier generation
    --skip-check                    write the files but don't run terraform

Exit status: 0 done, 1 generation refused (problems listed), 2 terraform check failed.

Credentials come from the usual AWS sources. With `aws login` sessions, export them first so
both boto3 and terraform see them:
    eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import textwrap
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tools.generation import GenerationContext, GenerationError  # noqa: E402
from tools.registry import INDEX_KEY, Registry, RegistryError  # noqa: E402
from tools.runner import (  # noqa: E402
    CHECK_FILE,
    RunnerError,
    generate,
    terraform_check,
    write_folder,
)

PLUGIN_CACHE = ROOT / "build" / ".terraform-plugin-cache"
CREDENTIALS_HINT = (
    "No usable AWS credentials. Run `aws login`, then:\n"
    '  eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE'
)


def _session_account(region: str) -> str:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    except (BotoCoreError, ClientError) as e:
        raise SystemExit(f"{CREDENTIALS_HINT}\n({e})") from None


def _load_registry(a: argparse.Namespace) -> tuple[Registry, str]:
    if a.registry_file:
        return Registry.from_file(a.registry_file), a.registry_file
    bucket = a.registry_bucket or os.environ.get("A2I_REGISTRY_BUCKET")
    if not bucket:  # the engine's own account, which may differ from --account
        bucket = f"a2i-registry-{_session_account(a.aws_region)}-{a.aws_region}"
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return Registry.from_s3(bucket, region=a.aws_region), f"s3://{bucket}/{INDEX_KEY}"
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchBucket", "NoSuchKey", "404"):
            raise SystemExit(
                f"no registry index at s3://{bucket}/{INDEX_KEY}; pass --registry-bucket "
                "(terraform -chdir=infra output -raw registry_bucket_name)"
            ) from None
        raise SystemExit(f"can't read s3://{bucket}/{INDEX_KEY}: {e}") from None
    except BotoCoreError as e:
        raise SystemExit(f"{CREDENTIALS_HINT}\n({e})") from None


def _pins(items: list[str]) -> dict[str, str]:
    pins = {}
    for item in items:
        module, sep, version = item.partition("=")
        if not sep or not module.strip() or not version.strip():
            raise SystemExit(f"--pin must be MODULE=VERSION, got {item!r}")
        pins[module.strip()] = version.strip()
    return pins


def _say(text: str = "", indent: int = 0) -> None:
    pad = " " * indent
    if not text:
        print()
        return
    print(textwrap.fill(text, 100, initial_indent=pad, subsequent_indent=pad + "  "))


def _print_generation(gen: Any) -> None:
    print("generation")
    for tool, r in gen.results.items():
        blocking = sum(p["severity"] == "blocking" for p in r["problems"])
        warnings = len(r["problems"]) - blocking
        state = "ok" if r["ok"] else "BLOCKED"
        print(
            f"  {tool:<14} {state:<8} {len(r['calls']):>2} call(s)  "
            f"{len(r['decisions']):>2} decision(s)  {warnings} warning(s)"
            + (f"  {blocking} blocking" if blocking else "")
        )
    warnings = gen.warnings()
    if warnings:
        print("\nwarnings (the Terraform is still generated)")
        for w in warnings:
            _say(f"- {w['tool']} / {w['resource']}: {w['message']}", 2)


def _print_check(check: Any) -> None:
    print()
    init = check.init
    print(f"terraform init      {'ok' if init.ok else 'FAILED'}  ({init.seconds} s)")
    if not init.ok:
        for line in init.output.splitlines()[-25:]:
            print(f"    {line}")
        if "credential" in init.output.lower() or "AccessDenied" in init.output:
            print(f"\n{CREDENTIALS_HINT}")
        return
    v = check.validate
    print(f"terraform validate  {'ok' if v.ok else 'FAILED'}  ({v.output}, {v.seconds} s)")
    for d in v.diagnostics:
        where = f"{d['file']}:{d['line']}" if d["file"] else ""
        _say(f"- [{d['severity']}] {where} {d['summary']}", 2)
        if d["detail"]:
            _say(d["detail"], 6)


def main(argv: list[str] | None = None) -> int:
    first_line = (__doc__ or "generate").strip().splitlines()[0]
    p = argparse.ArgumentParser(
        prog="generate", description=first_line, formatter_class=argparse.RawTextHelpFormatter
    )
    p.add_argument("--ir", required=True, help="the enriched IR (JSON)")
    p.add_argument("--account", help="12-digit account the Terraform is for (default: session's)")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--registry-bucket", help="registry bucket (default $A2I_REGISTRY_BUCKET)")
    src.add_argument("--registry-file", help="a local registry/index.json instead of S3")
    p.add_argument("--certificate-arn", help="ACM certificate for HTTPS listeners")
    p.add_argument("--alarm-topic", action="append", default=[], metavar="ARN")
    p.add_argument("--pin", action="append", default=[], metavar="MODULE=VERSION")
    p.add_argument("--out", help="output folder (default build/terraform/<job_id>)")
    p.add_argument("--replace", action="store_true", help="overwrite an earlier generation")
    p.add_argument("--skip-check", action="store_true", help="don't run terraform init/validate")
    p.add_argument("--aws-region", default=os.environ.get("AWS_REGION", "us-east-1"))
    a = p.parse_args(argv)

    ir_path = Path(a.ir)
    try:
        ir = json.loads(ir_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"no such file: {ir_path}") from None
    except json.JSONDecodeError as e:
        raise SystemExit(f"{ir_path} is not JSON: {e}") from None
    if not isinstance(ir, dict) or not isinstance(ir.get("job_id"), str):
        raise SystemExit(f"{ir_path} doesn't look like an IR (no job_id)")
    if a.account and not re.fullmatch(r"[0-9]{12}", a.account):
        raise SystemExit("--account must be 12 digits")

    account = a.account
    registry, registry_where = _load_registry(a)
    account_note = ""
    if account is None:
        account, account_note = _session_account(a.aws_region), " (from your AWS session)"

    try:
        context = GenerationContext(
            account,
            certificate_arn=a.certificate_arn,
            alarm_topic_arns=tuple(a.alarm_topic),
            module_versions=_pins(a.pin),
        )
        print(f"IR        {ir_path} (job {ir['job_id']}, stage {ir.get('stage')}, "
              f"{len(ir.get('resources', []))} resources)")  # fmt: skip
        print(f"registry  {registry_where} ({len(registry.modules())} modules, "
              f"published {registry.generated_at or '?'})")  # fmt: skip
        print(f"account   {account}{account_note}\n")
        gen = generate(ir, registry=registry, context=context)
    except (GenerationError, RegistryError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    _print_generation(gen)
    if not gen.ok:
        print(f"\nrefused: the Terraform was not written ({len(gen.problems)} problem(s))")
        for problem in gen.problems:
            _say(f"- {problem}", 2)
        return 1

    out = Path(a.out) if a.out else ROOT / "build" / "terraform" / ir["job_id"]
    try:
        folder = write_folder(gen.files, out, replace=a.replace)
    except RunnerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    evidence = json.loads(gen.files["generation.json"])
    variables = evidence["variables"]
    print(
        f"\nwrote {folder}/\n  {len(evidence['modules'])} module blocks, "
        f"{len(variables)} variable(s){' (' + ', '.join(variables) + ')' if variables else ''}, "
        f"files: {', '.join(sorted(gen.files))}"
    )

    if a.skip_check:
        print("\nterraform check skipped (--skip-check)")
        return 0
    try:
        check = terraform_check(folder, plugin_cache=PLUGIN_CACHE)
    except RunnerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    _print_check(check)
    verdict = "checked" if check.ok else "check FAILED"
    print(f"\n{verdict}: details in {folder}/{CHECK_FILE}")
    return 0 if check.ok else 2


if __name__ == "__main__":
    sys.exit(main())
