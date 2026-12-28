"""The orchestrator's validator in AWS: runs one attempt's checks in CodeBuild and waits.

    validator = CodeBuildValidator("a2i-validate")
    report = validator(store, 1, plan=True, variables={...}, placeholders={...})

It starts a build of the validation project (validation.run) for the job and attempt, waits for
it, and reads validation/attempt-<n>/report.json back from the job's artifacts. The agents never
get the read-only plan role: only the build has it (DESIGN.md §11, §12).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from tools.validation import REPORT_FILE, ValidationReport

DONE = {"SUCCEEDED", "FAILED", "FAULT", "TIMED_OUT", "STOPPED"}


class ValidationBuildError(RuntimeError):
    """The validation build didn't run the checks (it failed, timed out or was stopped)."""


class CodeBuildValidator:
    def __init__(
        self,
        project: str,
        *,
        client: Any = None,
        poll_seconds: float = 10.0,
        timeout_seconds: float = 1800.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if client is None:
            import boto3

            client = boto3.client("codebuild")
        self.project, self.client = project, client
        self.poll_seconds, self.timeout_seconds, self.sleep = poll_seconds, timeout_seconds, sleep
        self.builds: list[dict[str, str]] = []  # every build started: id and final status

    def __call__(
        self,
        store: Any,
        attempt: int,
        *,
        plan: bool,
        variables: dict[str, str],
        placeholders: dict[str, str],
        plugin_cache: Any = None,
    ) -> ValidationReport:
        env = {
            "JOB_ID": store.job_id,
            "ATTEMPT": str(attempt),
            "PLAN": "true" if plan else "false",
            "VARIABLES": json.dumps(variables, sort_keys=True),
            "PLACEHOLDERS": json.dumps(placeholders, sort_keys=True),
        }
        build = self.client.start_build(
            projectName=self.project,
            environmentVariablesOverride=[
                {"name": k, "value": v, "type": "PLAINTEXT"} for k, v in env.items()
            ],
            # a retried call within 5 minutes returns the same build, never a second one
            idempotencyToken=f"{store.job_id}-attempt-{attempt}"[:64],
        )["build"]
        build_id = build["id"]
        waited = 0.0
        status = build.get("buildStatus", "IN_PROGRESS")
        while status not in DONE:
            if waited >= self.timeout_seconds:
                self.client.stop_build(id=build_id)
                self.builds.append({"id": build_id, "status": "TIMED_OUT"})
                limit = f"{self.timeout_seconds:.0f} s"
                raise ValidationBuildError(
                    f"validation build {build_id} took over {limit}; it was stopped"
                )
            self.sleep(self.poll_seconds)
            waited += self.poll_seconds
            status = self.client.batch_get_builds(ids=[build_id])["builds"][0]["buildStatus"]
        self.builds.append({"id": build_id, "status": status})
        if status != "SUCCEEDED":
            raise ValidationBuildError(f"validation build {build_id} ended {status}; see its "
                                       "CodeBuild logs")  # fmt: skip
        report = ValidationReport.from_dict(
            store.read_json(f"validation/attempt-{attempt}/{REPORT_FILE}")
        )
        report.steps.insert(0, {"step": "codebuild", "ok": True, "build_id": build_id})
        return report
