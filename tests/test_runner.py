"""The generation runner (src/tools/runner.py) and its command line (scripts/generate.py)."""

import importlib.util
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from tools.assembly import EVIDENCE_FILE, TF_FILES
from tools.generation import GenerationContext, GenerationError
from tools.registry import Registry
from tools.runner import (
    CHECK_FILE,
    RunnerError,
    generate,
    terraform_check,
    write_folder,
)

ROOT = Path(__file__).resolve().parent.parent
BUCKET = "a2i-registry-123456789012-us-east-1"
NOW = "2026-12-24T10:00:00Z"
EXAMPLE = ROOT / "src/ir/examples/three_tier_web_enriched.json"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pm = _load("publish_modules", ROOT / "scripts/publish_modules.py")
cli = _load("generate_cli", ROOT / "scripts/generate.py")


@pytest.fixture(scope="module")
def index() -> dict:
    modules = pm.load_modules(ROOT / "modules", BUCKET, "us-east-1")
    return json.loads(json.dumps(pm.build_index(modules, None, BUCKET, "us-east-1", NOW)))


@pytest.fixture(scope="module")
def registry(index) -> Registry:
    return Registry(index)


@pytest.fixture
def ir() -> dict:
    return json.loads(EXAMPLE.read_text())


@pytest.fixture
def context() -> GenerationContext:
    return GenerationContext("123456789012")


def block_database(ir: dict) -> None:
    next(r for r in ir["resources"] if r["id"] == "rds_main")["properties"]["engine"] = "unknown"


# ---- generate -----------------------------------------------------------------------------------


def test_generate_gives_the_terraform_files(ir, registry, context):
    gen = generate(ir, registry=registry, context=context, fmt=False)
    assert gen.ok
    assert gen.problems == []
    assert set(gen.files) == {*TF_FILES, EVIDENCE_FILE}
    assert set(gen.results) == {
        "network", "compute", "storage", "database", "security", "observability"
    }  # fmt: skip


def test_generate_lists_warnings_with_their_tool(ir, registry, context):
    warnings = generate(ir, registry=registry, context=context, fmt=False).warnings()
    assert {(w["tool"], w["resource"]) for w in warnings} >= {("network", "alb_web")}
    assert all(w["severity"] == "warning" for w in warnings)


def test_generate_returns_problems_instead_of_files_when_blocked(ir, registry, context):
    block_database(ir)
    gen = generate(ir, registry=registry, context=context, fmt=False)
    assert not gen.ok
    assert gen.files is None
    assert any("database" in p and "engine" in p for p in gen.problems), gen.problems
    assert gen.results["database"]["ok"] is False


def test_generate_refuses_an_ir_that_is_not_enriched(ir, registry, context):
    ir["stage"] = "reviewed"
    with pytest.raises(GenerationError, match="enriched"):
        generate(ir, registry=registry, context=context)


# ---- write_folder -------------------------------------------------------------------------------


@pytest.fixture
def files(ir, registry, context) -> dict:
    return generate(ir, registry=registry, context=context, fmt=False).files


def test_write_folder_creates_the_folder(tmp_path, files):
    out = write_folder(files, tmp_path / "a" / "b")
    assert sorted(p.name for p in out.iterdir()) == sorted(files)
    assert (out / "main.tf").read_text() == files["main.tf"]


def test_write_folder_refuses_a_folder_that_is_not_empty(tmp_path, files):
    (tmp_path / "notes.txt").write_text("mine")
    with pytest.raises(RunnerError, match="not empty"):
        write_folder(files, tmp_path)
    assert (tmp_path / "notes.txt").read_text() == "mine"


def test_replace_clears_an_earlier_generation_and_its_check(tmp_path, files):
    write_folder(files, tmp_path)
    (tmp_path / ".terraform" / "modules").mkdir(parents=True)
    (tmp_path / ".terraform.lock.hcl").write_text("lock")
    (tmp_path / CHECK_FILE).write_text("{}")
    (tmp_path / "main.tf").write_text("stale")

    write_folder(files, tmp_path, replace=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(files)
    assert (tmp_path / "main.tf").read_text() == files["main.tf"]


def test_replace_refuses_a_folder_with_other_files(tmp_path, files):
    write_folder(files, tmp_path)
    (tmp_path / "notes.txt").write_text("mine")
    with pytest.raises(RunnerError, match=r"isn't an earlier generation.*notes\.txt"):
        write_folder(files, tmp_path, replace=True)
    assert (tmp_path / "notes.txt").exists()
    assert (tmp_path / "main.tf").exists()


def test_replace_refuses_a_folder_without_generation_evidence(tmp_path, files):
    (tmp_path / "main.tf").write_text("hand written")
    with pytest.raises(RunnerError, match="no generation.json"):
        write_folder(files, tmp_path, replace=True)
    assert (tmp_path / "main.tf").read_text() == "hand written"


def test_write_folder_refuses_a_file_path(tmp_path, files):
    target = tmp_path / "file"
    target.write_text("x")
    with pytest.raises(RunnerError, match="is a file"):
        write_folder(files, target)


# ---- terraform_check (with a stand-in terraform) -------------------------------------------------


def fake_terraform(tmp_path: Path, *, init_code=0, validate_json=None, validate_code=0) -> str:
    """A script that answers like terraform and records what it was asked."""
    log = tmp_path / "calls.log"
    validate = json.dumps(validate_json or {"valid": True, "error_count": 0, "warning_count": 0})
    script = tmp_path / "terraform"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$@ TF_IN_AUTOMATION=$TF_IN_AUTOMATION CACHE=$TF_PLUGIN_CACHE_DIR" >> "{log}"\n'
        'case "$2" in\n'
        f'  init) echo "Initializing modules..."; exit {init_code} ;;\n'
        f"  validate) echo '{validate}'; exit {validate_code} ;;\n"
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def test_check_runs_init_then_validate_and_saves_the_result(tmp_path):
    folder = tmp_path / "tf"
    folder.mkdir()
    tf = fake_terraform(tmp_path)
    check = terraform_check(folder, terraform=tf, plugin_cache=tmp_path / "cache")
    assert check.ok
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[0].startswith(f"-chdir={folder} init -backend=false -input=false -no-color")
    assert calls[1].startswith(f"-chdir={folder} validate -json")
    assert "TF_IN_AUTOMATION=1" in calls[0]
    assert f"CACHE={(tmp_path / 'cache').resolve()}" in calls[0]
    assert (tmp_path / "cache").is_dir()
    saved = json.loads((folder / CHECK_FILE).read_text())
    assert saved["ok"] is True
    assert saved["validate"]["output"] == "0 error(s), 0 warning(s)"


def test_check_stops_when_init_fails(tmp_path):
    folder = tmp_path / "tf"
    folder.mkdir()
    check = terraform_check(folder, terraform=fake_terraform(tmp_path, init_code=1))
    assert not check.ok
    assert check.validate is None
    assert "Initializing modules" in check.init.output
    assert len((tmp_path / "calls.log").read_text().splitlines()) == 1
    assert json.loads((folder / CHECK_FILE).read_text())["validate"] is None


def test_check_reports_validate_diagnostics(tmp_path):
    folder = tmp_path / "tf"
    folder.mkdir()
    report = {
        "valid": False, "error_count": 1, "warning_count": 0,
        "diagnostics": [{
            "severity": "error", "summary": "Unsupported argument",
            "detail": "An argument named \"bogus\" is not expected here.",
            "range": {"filename": "main.tf", "start": {"line": 12}},
        }],
    }  # fmt: skip
    check = terraform_check(folder, terraform=fake_terraform(tmp_path, validate_json=report,
                                                             validate_code=1))  # fmt: skip
    assert not check.ok
    assert check.validate.output == "1 error(s), 0 warning(s)"
    assert check.validate.diagnostics == [{
        "severity": "error", "summary": "Unsupported argument",
        "detail": "An argument named \"bogus\" is not expected here.",
        "file": "main.tf", "line": 12,
    }]  # fmt: skip


def test_check_needs_terraform(tmp_path):
    with pytest.raises(RunnerError, match="not installed"):
        terraform_check(tmp_path, terraform=str(tmp_path / "no-such-terraform"))


# ---- real terraform validate (opt in: needs internet for the AWS provider) -----------------------


@pytest.mark.skipif(
    not (shutil.which("terraform") and os.environ.get("A2I_TERRAFORM_TESTS")),
    reason="set A2I_TERRAFORM_TESTS=1 to run terraform init/validate (downloads the AWS provider)",
)
def test_generated_terraform_passes_terraform_validate(tmp_path, index, ir, context):
    """The real check, with module sources pointed at modules/ so no S3 access is needed."""
    local = json.loads(json.dumps(index))
    for name, entry in local["modules"].items():
        for version in entry["versions"].values():
            version["source"] = str(ROOT / "modules" / name)
    gen = generate(ir, registry=Registry(local), context=context)
    folder = write_folder(gen.files, tmp_path / "tf")
    check = terraform_check(folder, plugin_cache=ROOT / "build" / ".terraform-plugin-cache")
    assert check.init.ok, check.init.output
    assert check.ok, check.validate.diagnostics


# ---- the command line ---------------------------------------------------------------------------


@pytest.fixture
def index_file(tmp_path, index) -> Path:
    path = tmp_path / "index.json"
    path.write_text(json.dumps(index))
    return path


def run_cli(*args: str) -> int:
    return cli.main(list(args))


def test_cli_writes_the_folder(tmp_path, index_file, capsys):
    out = tmp_path / "tf"
    code = run_cli("--ir", str(EXAMPLE), "--registry-file", str(index_file),
                   "--account", "123456789012", "--out", str(out), "--skip-check")  # fmt: skip
    assert code == 0
    assert {p.name for p in out.iterdir()} == {*TF_FILES, EVIDENCE_FILE}
    text = capsys.readouterr().out
    assert "job job-01example0001" in text
    assert "11 module blocks, 1 variable(s) (certificate_arn)" in text
    assert "network / alb_web: no certificate given" in text
    assert "terraform check skipped" in text


def test_cli_passes_context_options_to_the_tools(tmp_path, index_file):
    cert = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555"
    topic = "arn:aws:sns:us-east-1:123456789012:alarms"
    out = tmp_path / "tf"
    code = run_cli("--ir", str(EXAMPLE), "--registry-file", str(index_file),
                   "--account", "123456789012", "--out", str(out), "--skip-check",
                   "--certificate-arn", cert, "--alarm-topic", topic,
                   "--pin", "security-kms=1.1.0")  # fmt: skip
    assert code == 0
    main_tf = (out / "main.tf").read_text()
    assert cert in main_tf
    assert topic in main_tf
    assert json.loads((out / EVIDENCE_FILE).read_text())["variables"] == []


def test_cli_needs_replace_for_an_existing_generation(tmp_path, index_file, capsys):
    args = ["--ir", str(EXAMPLE), "--registry-file", str(index_file),
            "--account", "123456789012", "--out", str(tmp_path / "tf"), "--skip-check"]  # fmt: skip
    assert run_cli(*args) == 0
    assert run_cli(*args) == 1
    assert "--replace" in capsys.readouterr().err
    assert run_cli(*args, "--replace") == 0


def test_cli_refuses_and_writes_nothing_when_blocked(tmp_path, index_file, ir, capsys):
    block_database(ir)
    ir_file = tmp_path / "ir.json"
    ir_file.write_text(json.dumps(ir))
    out = tmp_path / "tf"
    code = run_cli("--ir", str(ir_file), "--registry-file", str(index_file),
                   "--account", "123456789012", "--out", str(out))  # fmt: skip
    assert code == 1
    assert not out.exists()
    text = capsys.readouterr().out
    assert "database       BLOCKED" in text
    assert "refused: the Terraform was not written" in text


def test_cli_reports_an_unusable_ir(tmp_path, index_file, ir, capsys):
    ir["stage"] = "extracted"
    ir_file = tmp_path / "ir.json"
    ir_file.write_text(json.dumps(ir))
    code = run_cli("--ir", str(ir_file), "--registry-file", str(index_file),
                   "--account", "123456789012", "--skip-check")  # fmt: skip
    assert code == 1
    assert "enriched" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--ir", "missing.json"], "no such file"),
        (["--ir", str(EXAMPLE), "--account", "12345"], "12 digits"),
        (["--ir", str(EXAMPLE), "--account", "123456789012", "--pin", "data-rds"],
         "MODULE=VERSION"),
    ],
)  # fmt: skip
def test_cli_rejects_bad_arguments(args, message, index_file):
    with pytest.raises(SystemExit, match=message):
        run_cli(*args, "--registry-file", str(index_file), "--skip-check")


def test_cli_reports_a_failed_check_with_exit_2(tmp_path, index_file, monkeypatch, capsys):
    fake = fake_terraform(tmp_path, init_code=1)
    real_check = cli.terraform_check
    monkeypatch.setattr(cli, "terraform_check",
                        lambda folder, **kw: real_check(folder, terraform=fake))  # fmt: skip
    code = run_cli("--ir", str(EXAMPLE), "--registry-file", str(index_file),
                   "--account", "123456789012", "--out", str(tmp_path / "tf"))  # fmt: skip
    assert code == 2
    text = capsys.readouterr().out
    assert "terraform init      FAILED" in text
    assert "check FAILED" in text
