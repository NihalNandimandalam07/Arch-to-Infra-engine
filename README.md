# Arch-to-Infra-engine

PoC that transforms AWS architecture diagrams into validated and security-compliant Terraform configurations.

An engineer uploads a diagram. Amazon Bedrock extracts it into a reviewable **Architecture IR**, and an engineer confirms the IR. A multi-agent workflow on Amazon Bedrock AgentCore then generates Terraform using only approved, version-pinned modules. Generated code is validated with `terraform plan`, OPA, tflint and checkov, with automatic repair, and goes to a person for final approval.

See [docs/DESIGN.md](docs/DESIGN.md) for the full solution design.

## Repository layout

| Path | Contents |
|---|---|
| `docs/` | Solution design, and later the runbook and playbook |
| `src/ir/` | Architecture IR JSON Schema, examples, validation helpers |
| `tests/` | Unit and golden tests |
| `samples/` | Test diagrams (see [samples/README.md](samples/README.md)) |

More folders (`infra/`, `src/api/`, `src/agents/`, `modules/`, `policies/`, …) are added as each phase is built. See DESIGN.md §14.

## Development setup

Prerequisites: [uv](https://docs.astral.sh/uv/), Terraform ≥ 1.10, and the AWS CLI v2 with access to the sandbox account.

```bash
uv sync                  # creates/updates .venv (Python 3.12) with all dependencies
uv run pytest            # run tests
uv run ruff check .      # lint
uv run ruff format .     # format
```

The engine is deployed to **us-east-1**, and the region is set explicitly in code. For ad-hoc CLI commands, run `export AWS_REGION=us-east-1`.

## Generate Terraform from an enriched IR

`scripts/generate.py` runs the six generation tools and the Assembly tool on an enriched IR. It writes the Terraform folder, then runs `terraform init -backend=false` and `terraform validate` in it. Nothing is planned or applied. AWS is only read: the registry index and the module zips.

```bash
eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE   # after `aws login`
uv run scripts/generate.py --ir src/ir/examples/three_tier_web_enriched.json
```

- **Output:** goes to `build/terraform/<job_id>/`, which git ignores. To overwrite an earlier generation there, add `--replace`.
- **Other options:** `--account`, `--certificate-arn`, `--alarm-topic`, `--pin MODULE=VERSION`, `--registry-file` (offline) and `--skip-check`. Run with `--help` for details.
- **Exit status:** 0 means done, 1 means the generation was refused (the reasons are listed), and 2 means the Terraform check failed.
- **Real Terraform check in the tests:** `A2I_TERRAFORM_TESTS=1 uv run pytest tests/test_runner.py` runs the real `terraform validate`, using the local `modules/` folders.

## Run a whole job with the agents

`scripts/run_job.py` runs the AI orchestrator on a reviewed IR. Claude calls the four agents in turn (Architecture, Requirements, Standards, Generation), then checks the Terraform. If an attempt fails, it repairs it through the Requirements agent, up to 3 attempts in total. Nothing is created in AWS: the command calls Claude on Bedrock (roughly a dollar or two per job) and reads AWS.

```bash
eval "$(aws configure export-credentials --format env)"; unset AWS_PROFILE; export AWS_REGION=us-east-1
uv run scripts/run_job.py --ir src/ir/examples/three_tier_web_reviewed.json --plan
```

- **Checks:** `terraform init` and `validate`. With `--plan`, also a read-only `terraform plan` and the 15 policies in `policies/` on the plan. If you give no `--certificate-arn`, the plan uses a placeholder certificate and the report says so.
- **Output:** everything goes to `build/jobs/<job_id>/`, which git ignores:
  - `ir/` and `analysis/`: the agents' outputs, with earlier versions in `history/`;
  - `terraform/attempt-<n>/`: each attempt's Terraform;
  - `validation/attempt-<n>/`: `report.json`, plus `plan.json` with `--plan`;
  - `runs/`: every agent run, and the job report `runs/job.json`.

  To start a job again, add `--replace`.
- **Other options:** `--account`, `--alarm-topic`, `--pin`, `--registry-file`, and `--kb-id` (offers `kb_search` to the Requirements agent). Run with `--help` for details.
- **Exit status:** 0 means succeeded, 1 means it needs attention, and 2 means it failed.
