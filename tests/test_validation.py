"""The local validation step (src/tools/validation.py), with a fake terraform and the real OPA."""

import copy
import json
import shutil
import stat
import sys
from pathlib import Path

import pytest

from tools.validation import PLACEHOLDERS, plan_variables, validate_attempt

ROOT = Path(__file__).resolve().parent.parent
PLAN = json.loads((ROOT / "tests/fixtures/plan_three_tier.json").read_text())
needs_opa = pytest.mark.skipif(shutil.which("opa") is None, reason="opa is not installed")

FAKE_TERRAFORM = f"""#!{sys.executable}
import json, os, sys
cfg = json.load(open(os.environ["FAKE_TF_CONFIG"]))
args = sys.argv[1:]
with open(cfg["log"], "a") as f:
    f.write(json.dumps(args) + "\\n")
cmd = next(a for a in args if not a.startswith("-"))
spec = cfg.get(cmd, {{}})
sys.stdout.write(spec.get("stdout", ""))
sys.stderr.write(spec.get("stderr", ""))
if cmd == "plan" and spec.get("code", 0) == 0:
    out = next(a for a in args if a.startswith("-out=")).split("=", 1)[1]
    open(out, "w").write("binary plan")
sys.exit(spec.get("code", 0))
"""

VALID = {"stdout": json.dumps({"valid": True, "error_count": 0, "warning_count": 0,
                               "diagnostics": []})}  # fmt: skip


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Returns setup(**commands) -> (terraform path, tf_dir, out_dir, log path)."""

    def setup(**commands):
        (tmp_path / "bin").mkdir()
        binary = tmp_path / "bin" / "terraform"
        binary.write_text(FAKE_TERRAFORM)
        binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
        log = tmp_path / "calls.log"
        config = {"log": str(log), "validate": VALID,
                  "plan": {"stdout": "Plan: 85 to add, 0 to change, 0 to destroy."},
                  "show": {"stdout": json.dumps(PLAN)}, **commands}  # fmt: skip
        (tmp_path / "config.json").write_text(json.dumps(config))
        monkeypatch.setenv("FAKE_TF_CONFIG", str(tmp_path / "config.json"))
        tf_dir = tmp_path / "terraform/attempt-1"
        tf_dir.mkdir(parents=True)
        return str(binary), tf_dir, tmp_path / "validation/attempt-1", log

    return setup


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_init_and_validate_only_without_plan(fake):
    terraform, tf_dir, out_dir, log = fake()
    report = validate_attempt(tf_dir, out_dir, terraform=terraform)
    assert report.passed and not report.errors
    assert [s["step"] for s in report.steps] == ["init", "validate"]
    assert [next(a for a in c if not a.startswith("-")) for c in calls(log)] == ["init", "validate"]
    saved = json.loads((out_dir / "report.json").read_text())
    assert saved["passed"] is True and saved["plan_enabled"] is False


@needs_opa
def test_plan_and_policies_pass_on_the_real_plan(fake):
    terraform, tf_dir, out_dir, log = fake()
    cert = PLACEHOLDERS["certificate_arn"].format(account="123456789012", region="us-east-1")
    report = validate_attempt(tf_dir, out_dir, plan=True, terraform=terraform,
                              variables={"certificate_arn": cert},
                              placeholders={"certificate_arn": cert})  # fmt: skip
    assert report.passed, report.errors
    assert [s["step"] for s in report.steps] == ["init", "validate", "plan", "show", "policies"]
    plan_call = next(c for c in calls(log) if "plan" in c)
    assert f"-var=certificate_arn={cert}" in plan_call and "-lock=false" in plan_call
    assert any(a.startswith("-out=") and a.endswith("validation/attempt-1/tfplan")
               for a in plan_call)  # fmt: skip
    assert json.loads((out_dir / "plan.json").read_text()) == PLAN
    assert "85 to add" in (out_dir / "plan.txt").read_text()
    assert json.loads((out_dir / "report.json").read_text())["placeholders"] == {
        "certificate_arn": cert
    }


@needs_opa
def test_a_policy_violation_is_a_policy_error(fake):
    broken = copy.deepcopy(PLAN)
    for rc in broken["resource_changes"]:
        if rc["type"] == "aws_db_instance":
            rc["change"]["after"]["publicly_accessible"] = True
    terraform, tf_dir, out_dir, _ = fake(show={"stdout": json.dumps(broken)})
    report = validate_attempt(tf_dir, out_dir, plan=True, terraform=terraform)
    assert not report.passed
    assert report.categories == ["policy"]
    error = report.errors[0]
    assert error.rule_id == "RDS-001" and error.resource.endswith("aws_db_instance.this")


def test_validate_errors_are_hcl_or_dependency(fake):
    diagnostics = [
        {"severity": "error", "summary": "Unsupported argument",
         "detail": 'An argument named "foo" is not expected here.',
         "range": {"filename": "main.tf", "start": {"line": 12}}},
        {"severity": "error", "summary": "Reference to undeclared module",
         "detail": 'No module call named "kms_x" is declared.',
         "range": {"filename": "main.tf", "start": {"line": 40}}},
        {"severity": "warning", "summary": "Deprecated attribute", "detail": ""},
    ]  # fmt: skip
    validate = {"stdout": json.dumps({"valid": False, "error_count": 2, "warning_count": 1,
                                      "diagnostics": diagnostics}), "code": 1}  # fmt: skip
    terraform, tf_dir, out_dir, log = fake(validate=validate)
    report = validate_attempt(tf_dir, out_dir, plan=True, terraform=terraform)
    assert not report.passed
    assert [(e.category, e.line) for e in report.errors] == [("hcl", 12), ("dependency", 40)]
    assert report.warnings[0]["message"].startswith("Deprecated attribute")
    assert not any("plan" in c for c in calls(log)), "no plan after a failed validate"


def test_init_failure_from_credentials_is_environment(fake):
    terraform, tf_dir, out_dir, _ = fake(
        init={"stderr": "Error: No valid credential sources found", "code": 1}
    )
    report = validate_attempt(tf_dir, out_dir, terraform=terraform)
    assert report.categories == ["environment"]
    assert [s["step"] for s in report.steps] == ["init"]


def test_a_rejected_value_in_plan_is_a_plan_error(fake):
    terraform, tf_dir, out_dir, _ = fake(
        plan={"stderr": "Error: expected engine_version to be one of ...", "code": 1}
    )
    report = validate_attempt(tf_dir, out_dir, plan=True, terraform=terraform)
    assert report.categories == ["plan"]
    assert "engine_version" in report.errors[0].message


def test_expired_credentials_in_plan_are_an_environment_error(fake):
    terraform, tf_dir, out_dir, _ = fake(
        plan={"stderr": "Error: ExpiredToken: the security token has expired", "code": 1}
    )
    report = validate_attempt(tf_dir, out_dir, plan=True, terraform=terraform)
    assert report.categories == ["environment"]


def test_missing_terraform_is_an_environment_error(tmp_path):
    report = validate_attempt(tmp_path, tmp_path / "out", terraform="no-such-terraform-binary")
    assert report.categories == ["environment"] and not report.passed


def test_plan_variables_uses_given_values_then_placeholders():
    values, placeholders, missing = plan_variables(
        ["certificate_arn", "db_password"], {}, account="123456789012", region="us-east-1"
    )
    assert values["certificate_arn"].startswith("arn:aws:acm:us-east-1:123456789012:certificate/")
    assert placeholders == {"certificate_arn": values["certificate_arn"]}
    assert missing == ["db_password"]

    given = {"certificate_arn": "arn:aws:acm:us-east-1:123456789012:certificate/real"}
    values, placeholders, missing = plan_variables(
        ["certificate_arn"], given, account="123456789012", region="us-east-1"
    )
    assert values == given and placeholders == {} and missing == []
