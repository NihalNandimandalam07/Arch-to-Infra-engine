"""Checking one generated Terraform attempt on your machine (DESIGN.md §11).

This is the local version of the validation step that CodeBuild runs in the AWS pipeline:

    report = validate_attempt("jobs/<job>/terraform/attempt-1", "jobs/<job>/validation/attempt-1",
                              plan=True, variables={"certificate_arn": "arn:aws:acm:..."})
    report.passed, report.errors

1. `terraform init -backend=false` and `terraform validate` (tools.runner.terraform_check).
2. With plan=True: `terraform plan` (reads AWS with your credentials, creates nothing, keeps no
   state), `terraform show -json` -> plan.json, then the policy library on the plan
   (tools.policies.evaluate): a violation is an error, a warning is shown.
3. Everything is normalized into report.json: {passed, steps, errors, warnings}. Each error has
   a category, so the orchestrator knows what kind of failure it is:

    hcl          the Terraform doesn't parse or validate
    dependency   a module output or module call that doesn't exist
    plan         terraform plan rejected a value
    policy       the plan breaks a security policy
    environment  credentials, network or a missing program: no agent can fix it
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tools.policies import POLICIES_DIR, PolicyError, evaluate
from tools.runner import RunnerError, terraform_check

REPORT_FILE = "report.json"
CATEGORIES = ("hcl", "dependency", "plan", "policy", "environment")
_ENVIRONMENT = re.compile(
    r"credential|ExpiredToken|AccessDenied|InvalidClientTokenId|UnrecognizedClient|"
    r"security token|timed out|dial tcp|no such host|connection refused|i/o timeout|"
    r"not installed",
    re.I,
)
_DEPENDENCY = re.compile(r"undeclared module|Unsupported attribute|Module not installed", re.I)
# Values used only so `terraform plan` can run when the real one wasn't given. The report lists
# them, so nobody mistakes the plan for the real deployment.
PLACEHOLDERS = {
    "certificate_arn": "arn:aws:acm:{region}:{account}:certificate/"
    "00000000-0000-0000-0000-000000000000",
}


@dataclass
class ValidationError:
    source: str  # init | validate | plan | policy
    category: str  # one of CATEGORIES
    message: str
    rule_id: str = ""
    resource: str = ""
    file: str = ""
    line: int | None = None


@dataclass
class ValidationReport:
    passed: bool
    plan_enabled: bool
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    placeholders: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ValidationReport:
        """A report read back from report.json (e.g. written by the CodeBuild runner)."""
        fields = {f for f in ValidationError.__dataclass_fields__}
        return cls(
            passed=bool(data["passed"]),
            plan_enabled=bool(data["plan_enabled"]),
            steps=list(data.get("steps", [])),
            errors=[
                ValidationError(**{k: v for k, v in e.items() if k in fields})
                for e in data.get("errors", [])
            ],  # fmt: skip
            warnings=list(data.get("warnings", [])),
            placeholders=dict(data.get("placeholders", {})),
        )

    @property
    def categories(self) -> list[str]:
        return sorted({e.category for e in self.errors})

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "plan_enabled": self.plan_enabled,
            "categories": self.categories,
            "steps": self.steps,
            "errors": [asdict(e) for e in self.errors],
            "warnings": self.warnings,
            "placeholders": self.placeholders,
        }


def plan_variables(
    names: list[str], given: dict[str, str], *, account: str, region: str
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Values for the Terraform's variables: (values, placeholders used, names with no value)."""
    values, placeholders, missing = {}, {}, []
    for name in names:
        if name in given:
            values[name] = given[name]
        elif name in PLACEHOLDERS:
            values[name] = placeholders[name] = PLACEHOLDERS[name].format(
                account=account, region=region
            )
        else:
            missing.append(name)
    return values, placeholders, missing


def _tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def _category(text: str, default: str) -> str:
    return "environment" if _ENVIRONMENT.search(text) else default


def validate_attempt(
    tf_dir: str | Path,
    out_dir: str | Path,
    *,
    plan: bool = False,
    variables: dict[str, str] | None = None,
    placeholders: dict[str, str] | None = None,
    plugin_cache: str | Path | None = None,
    policies_dir: str | Path = POLICIES_DIR,
    terraform: str = "terraform",
    opa: str = "opa",
    timeout: int = 900,
) -> ValidationReport:
    """Check one attempt's folder; writes report.json (and plan.json, plan.txt) to out_dir."""
    tf_dir, out_dir = Path(tf_dir), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = ValidationReport(False, plan, placeholders=dict(placeholders or {}))
    try:
        _check(report, tf_dir, plugin_cache, terraform, timeout)
        if plan and not report.errors:
            _plan(report, tf_dir, out_dir, variables or {}, terraform, timeout)
        if plan and not report.errors:
            _policies(report, out_dir, policies_dir, opa)
    except RunnerError as e:  # terraform not installed
        report.errors.append(ValidationError("init", "environment", str(e)))
    report.passed = not report.errors
    (out_dir / REPORT_FILE).write_text(json.dumps(report.to_dict(), indent=2) + "\n", "utf-8")
    return report


def _check(report: ValidationReport, tf_dir: Path, plugin_cache, terraform, timeout) -> None:
    check = terraform_check(tf_dir, plugin_cache=plugin_cache, timeout=timeout,
                            terraform=terraform)  # fmt: skip
    report.steps.append({"step": "init", "ok": check.init.ok, "seconds": check.init.seconds})
    if not check.init.ok:
        report.errors.append(ValidationError(
            "init", _category(check.init.output, "hcl"), _tail(check.init.output)
        ))  # fmt: skip
        return
    v = check.validate
    report.steps.append({"step": "validate", "ok": v.ok, "seconds": v.seconds,
                         "summary": v.output})  # fmt: skip
    for d in v.diagnostics:
        text = f"{d['summary']}: {d['detail']}".strip(": ")
        if d["severity"] == "error":
            report.errors.append(ValidationError(
                "validate", "dependency" if _DEPENDENCY.search(text) else "hcl", text,
                file=d["file"], line=d["line"],
            ))  # fmt: skip
        else:
            report.warnings.append({"source": "validate", "message": text, "file": d["file"]})
    if not v.ok and not any(e.source == "validate" for e in report.errors):
        report.errors.append(ValidationError("validate", "hcl", v.output or "validate failed"))


def _run(binary: str, args: list[str], timeout: int) -> tuple[int, str, float]:
    env = {**os.environ, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0"}
    start = time.monotonic()
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
            [binary, *args], capture_output=True, text=True, env=env, check=False,
            timeout=timeout,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout} s", round(time.monotonic() - start, 1)
    return done.returncode, done.stdout + done.stderr, round(time.monotonic() - start, 1)


def _plan(report, tf_dir: Path, out_dir: Path, variables, terraform, timeout) -> None:
    binary = shutil.which(terraform)
    if binary is None:
        raise RunnerError("terraform is not installed")
    tfplan = (out_dir / "tfplan").resolve()
    args = [f"-chdir={tf_dir}", "plan", "-input=false", "-no-color", "-lock=false",
            f"-out={tfplan}"]  # fmt: skip
    for name, value in sorted(variables.items()):
        args.append(f"-var={name}={value}")
    code, output, secs = _run(binary, args, timeout)
    report.steps.append({"step": "plan", "ok": code == 0, "seconds": secs})
    if code != 0:
        report.errors.append(ValidationError("plan", _category(output, "plan"), _tail(output)))
        return
    (out_dir / "plan.txt").write_text(output, encoding="utf-8")
    code, output, secs = _run(binary, [f"-chdir={tf_dir}", "show", "-json", str(tfplan)], timeout)
    report.steps.append({"step": "show", "ok": code == 0, "seconds": secs})
    if code != 0:
        report.errors.append(ValidationError("plan", "plan", _tail(output)))
        return
    (out_dir / "plan.json").write_text(output, encoding="utf-8")


def _policies(report: ValidationReport, out_dir: Path, policies_dir, opa: str) -> None:
    start = time.monotonic()
    try:
        plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
        result = evaluate(plan, directory=policies_dir, opa=opa)
    except (PolicyError, json.JSONDecodeError) as e:
        report.steps.append({"step": "policies", "ok": False,
                             "seconds": round(time.monotonic() - start, 1)})  # fmt: skip
        report.errors.append(ValidationError("policy", "environment", f"policy check failed: {e}"))
        return
    report.steps.append({
        "step": "policies", "ok": result["passed"], "seconds": round(time.monotonic() - start, 1),
        "violations": len(result["violations"]), "warnings": len(result["warnings"]),
    })  # fmt: skip
    for v in result["violations"]:
        report.errors.append(ValidationError(
            "policy", "policy", v["message"], rule_id=v["policy"], resource=v["resource"]
        ))  # fmt: skip
    for w in result["warnings"]:
        report.warnings.append({"source": "policy", "rule_id": w["policy"],
                                "resource": w["resource"], "message": w["message"]})  # fmt: skip
