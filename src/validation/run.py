"""The CodeBuild validation runner (DESIGN.md §11): checks one attempt of one job.

CodeBuild runs `python -m validation.run` with these environment variables:

    ARTIFACTS_BUCKET   the engine's artifacts bucket (set on the project)
    JOB_ID, ATTEMPT    which attempt to check (set per build by validation.client)
    PLAN               "true" to also run terraform plan and the policies
    VARIABLES          JSON object of Terraform variable values for the plan
    PLACEHOLDERS       JSON object: which of those values are placeholders

It downloads jobs/<job_id>/terraform/attempt-<n>/ to a scratch folder, runs the same checks as
run_job.py does locally (tools.validation.validate_attempt), and uploads report.json, plan.json
and plan.txt to jobs/<job_id>/validation/attempt-<n>/. The build role is the read-only plan
role: it can read AWS for the plan and write only those reports.

The build succeeds when the checks ran, whatever they found: failures are in report.json. It
fails only if the checks couldn't run (bad input, S3 unreachable).
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agents.artifacts import S3ArtifactStore
from agents.generation import MAX_ATTEMPTS, folder
from tools.validation import REPORT_FILE, validate_attempt

UPLOADED = (REPORT_FILE, "plan.json", "plan.txt")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _json_object(env: Mapping[str, str], name: str) -> dict[str, str]:
    value = json.loads(env.get(name) or "{}")
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and _NAME.match(k) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError(f"{name} must be a JSON object of Terraform variable names to strings")
    return value


def run(env: Mapping[str, str], *, client: Any = None, workdir: Path | None = None,
        **validate_kwargs: Any) -> dict[str, Any]:  # fmt: skip
    """Check one attempt; returns the report (also uploaded). validate_kwargs are for tests."""
    attempt = int(env["ATTEMPT"])
    if not 1 <= attempt <= MAX_ATTEMPTS:
        raise ValueError(f"ATTEMPT must be 1-{MAX_ATTEMPTS}")
    store = S3ArtifactStore(env["ARTIFACTS_BUCKET"], env["JOB_ID"], client=client)
    variables = _json_object(env, "VARIABLES")
    placeholders = _json_object(env, "PLACEHOLDERS")

    work = workdir or Path(tempfile.mkdtemp(prefix="a2i-validate-"))
    tf_dir, out_dir = work / "terraform", work / "validation"
    tf_dir.mkdir(parents=True, exist_ok=True)
    keys = store.list(folder(attempt))
    if not keys:
        raise ValueError(f"no files in {folder(attempt)} for job {store.job_id}")
    for key in keys:
        (tf_dir / key.rsplit("/", 1)[1]).write_text(store.read_text(key), encoding="utf-8")

    report = validate_attempt(tf_dir, out_dir, plan=env.get("PLAN") == "true",
                              variables=variables, placeholders=placeholders,
                              **validate_kwargs)  # fmt: skip
    for name in UPLOADED:
        path = out_dir / name
        if path.exists():  # a retried build replaces its own earlier reports
            store.write_text(f"validation/attempt-{attempt}/{name}",
                             path.read_text(encoding="utf-8"), overwrite=True)  # fmt: skip
    return report.to_dict()


def main() -> int:
    report = run(os.environ, plugin_cache=os.environ.get("TF_PLUGIN_CACHE_DIR"))
    print(json.dumps({"passed": report["passed"], "categories": report["categories"],
                      "steps": [(s["step"], s["ok"]) for s in report["steps"]]}))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
