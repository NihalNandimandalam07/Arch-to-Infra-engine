"""The generation runner: enriched IR -> a checked Terraform folder (DESIGN.md §9).

This joins the pieces built so far, in the order the Terraform Generation agent will use them:

    gen = generate(ir, registry=registry, context=GenerationContext("123456789012"))
    if gen.ok:
        folder = write_folder(gen.files, "build/terraform/<job>")
        check = terraform_check(folder)          # terraform init + terraform validate

- generate() runs the six generation tools and the Assembly tool. A blocking problem in a tool,
  or calls that don't fit together, come back in `problems` instead of files.
- write_folder() writes the files to a new or empty folder. With replace=True it may first clear
  a folder that holds an earlier generation, and nothing else.
- terraform_check() runs `terraform init -backend=false` (downloads the modules from the registry
  bucket and the AWS provider) and `terraform validate`, and saves the result in the folder as
  terraform_check.json. Neither command reads or changes anything deployed.

scripts/generate.py is the command-line front end.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tools.assembly import EVIDENCE_FILE, TF_FILES, AssemblyError, assemble
from tools.generation import GenerationContext, run_all
from tools.registry import Registry

CHECK_FILE = "terraform_check.json"
# Everything a generation (and its check) puts in a folder. Only these may be cleared by replace.
GENERATED = {*TF_FILES, EVIDENCE_FILE, CHECK_FILE, ".terraform", ".terraform.lock.hcl"}


class RunnerError(RuntimeError):
    """The runner can't go on (bad output folder, terraform missing)."""


@dataclass
class Generation:
    """What generate() produced: the tool results and either files or the reasons there are none."""

    results: dict[str, dict[str, Any]]
    files: dict[str, str] | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.files is not None and not self.problems

    def warnings(self) -> list[dict[str, Any]]:
        return [
            {"tool": tool, **p}
            for tool, result in self.results.items()
            for p in result["problems"]
            if p["severity"] == "warning"
        ]


@dataclass
class Step:
    """One terraform command's outcome."""

    command: str
    ok: bool
    seconds: float
    output: str = ""  # the command's text output (init) or a short summary (validate)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)  # validate only

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "ok": self.ok,
            "seconds": self.seconds,
            "output": self.output,
            "diagnostics": self.diagnostics,
        }


@dataclass
class Check:
    """terraform init + validate. validate is None when init failed (it can't run then)."""

    init: Step
    validate: Step | None

    @property
    def ok(self) -> bool:
        return self.init.ok and self.validate is not None and self.validate.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "init": self.init.to_dict(),
            "validate": self.validate.to_dict() if self.validate else None,
        }


# ---- generate ----------------------------------------------------------------------------------


def generate(
    ir: dict[str, Any],
    *,
    registry: Registry,
    context: GenerationContext,
    fmt: bool | None = None,
) -> Generation:
    """Run the six generation tools, then Assembly. Raises GenerationError if the IR itself
    can't be used (wrong stage, invalid); every other problem comes back in `problems`."""
    results = run_all(ir, registry=registry, context=context)
    try:
        files = assemble(results, ir, registry=registry, fmt=fmt)
    except AssemblyError as e:
        return Generation(results, problems=list(e.problems))
    return Generation(results, files=files)


# ---- write -------------------------------------------------------------------------------------


def write_folder(files: dict[str, str], directory: str | Path, *, replace: bool = False) -> Path:
    """Write the files into a new or empty folder.

    replace=True first clears a folder that holds an earlier generation (it has generation.json
    and only files a generation makes). Any other folder is refused, so a wrong --out can never
    delete someone's work.
    """
    path = Path(directory)
    if path.exists() and not path.is_dir():
        raise RunnerError(f"{path} is a file, not a folder")
    entries = sorted(p.name for p in path.iterdir()) if path.exists() else []
    if entries:
        if not replace:
            raise RunnerError(
                f"{path} is not empty; use a new folder, or --replace to overwrite an earlier "
                "generation there"
            )
        foreign = [e for e in entries if e not in GENERATED]
        if EVIDENCE_FILE not in entries or foreign:
            reason = f"it also holds {', '.join(foreign)}" if foreign else f"no {EVIDENCE_FILE}"
            raise RunnerError(f"won't replace {path}: it isn't an earlier generation ({reason})")
        for name in entries:
            target = path / name
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
    path.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (path / name).write_text(text, encoding="utf-8")
    return path


# ---- terraform check ---------------------------------------------------------------------------


def terraform_check(
    directory: str | Path,
    *,
    plugin_cache: str | Path | None = None,
    timeout: int = 900,
    terraform: str = "terraform",
) -> Check:
    """`terraform init -backend=false` then `terraform validate`, saved to terraform_check.json.

    init needs AWS credentials that can read the registry bucket (the module sources are
    s3:: URLs) and internet access for the AWS provider. plugin_cache keeps downloaded providers
    between runs.
    """
    binary = shutil.which(terraform)
    if binary is None:
        raise RunnerError("terraform is not installed (https://developer.hashicorp.com/terraform)")
    path = Path(directory)
    env = {**os.environ, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0"}
    if plugin_cache is not None:
        Path(plugin_cache).mkdir(parents=True, exist_ok=True)
        env["TF_PLUGIN_CACHE_DIR"] = str(Path(plugin_cache).resolve())

    def run(*args: str) -> tuple[int, str, str, float]:
        start = time.monotonic()
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
                [binary, f"-chdir={path}", *args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {timeout} s", round(time.monotonic() - start, 1)
        return done.returncode, done.stdout, done.stderr, round(time.monotonic() - start, 1)

    code, out, err, secs = run("init", "-backend=false", "-input=false", "-no-color")
    init = Step("terraform init -backend=false", code == 0, secs, (out + err).strip())
    validate = None
    if init.ok:
        code, out, err, secs = run("validate", "-json", "-no-color")
        validate = _validate_step(code, out, err, secs)

    check = Check(init, validate)
    (path / CHECK_FILE).write_text(json.dumps(check.to_dict(), indent=2) + "\n", encoding="utf-8")
    return check


def _validate_step(code: int, out: str, err: str, secs: float) -> Step:
    try:
        report = json.loads(out)
    except json.JSONDecodeError:
        return Step("terraform validate", False, secs, (out + err).strip() or f"exit {code}")
    diagnostics = [
        {
            "severity": d.get("severity", ""),
            "summary": d.get("summary", ""),
            "detail": d.get("detail", ""),
            "file": (d.get("range") or {}).get("filename", ""),
            "line": ((d.get("range") or {}).get("start") or {}).get("line"),
        }
        for d in report.get("diagnostics", [])
    ]
    errors = report.get("error_count", 0)
    summary = f"{errors} error(s), {report.get('warning_count', 0)} warning(s)"
    return Step("terraform validate", bool(report.get("valid")) and code == 0, secs, summary,
                diagnostics)  # fmt: skip
