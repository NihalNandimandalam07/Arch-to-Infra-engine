# Agentic Architecture Diagram-to-Infrastructure Engine: Solution Design

Status: **Draft v0.1** (Week 1, Discovery & Solution Design)
Scope: PoC up to and including **Human Approval**. Nothing is applied to any account.

---

## 1. Purpose and scope

The engine turns an AWS architecture diagram (PNG/JPG/PDF) plus deployment parameters into Terraform that:

- uses **only** modules from our Approved Module Registry, at pinned versions;
- passes `terraform validate`/`plan`, OPA policies, tflint and checkov;
- is reviewed by an engineer (IR review) and approved by a person (final approval), with all evidence retained.

The guiding principle is **"AI interprets the architecture, deterministic tools generate the infrastructure."** LLMs extract and reason over the diagram and pick modules and parameters. They never write raw HCL. Every HCL line is rendered by code from an approved module template and checked against that module's schema.

### In scope (PoC)

Core 3-tier services only:

| Domain | Services |
|---|---|
| Network | VPC, subnets (public / private-app / private-data), Internet Gateway, NAT Gateway, route tables, ALB |
| Compute | EC2 instance, Auto Scaling Group (with launch template) |
| Storage | S3 |
| Database | RDS (PostgreSQL / MySQL / MariaDB) |
| Security & IAM | Security groups, IAM roles / instance profiles, KMS keys |
| Observability | CloudWatch log groups and alarms, VPC flow logs |

Serverless, containers and edge/data services come in later phases. The IR schema is versioned so they can be added without breaking changes.

### Out of scope (PoC)

- `terraform apply` to any environment.
- Multi-account / landing-zone placement.
- Rich web UI. Reviews happen over email, the CLI and the API.

---

## 2. Key decisions

| # | Decision | Rationale |
|---|---|---|
| D1 | The engine's own infrastructure is written in **Terraform** | Same tool as the engine's output, and familiar to the RSA audience. |
| D2 | **In-repo approved modules** (`modules/`), semver-tagged and published to S3 | Full control over inputs/outputs, secure defaults and schemas. No surprises from upstream modules. |
| D3 | Region **us-east-1** | Widest Bedrock and AgentCore availability. The region is set explicitly in code and never taken from the CLI default. |
| D4 | Agents built with **Strands Agents SDK**, hosted on **AgentCore Runtime** | As in the proposal. Agents-as-tools pattern under one orchestrator. |
| D5 | **AWS Step Functions** owns job state, retries and human checkpoints | Agents stay stateless. Waits use `.waitForTaskToken`. |
| D6 | **Email via SNS** for both human checkpoints | Already in the reference architecture. Can switch to SES for HTML emails without changing the workflow. |
| D7 | Architecture IR is a **versioned JSON Schema contract** (`src/ir/schema.json`) | A single contract between extraction, review, agents and tools. |
| D8 | Python **3.12** for all engine code | Strands and AgentCore require 3.10+. |
| D9 | **Claude Sonnet 5** for extraction and all agents, set per stage in config. Called through the **Anthropic Messages API on Amazon Bedrock** (`bedrock-mantle` endpoint, model `anthropic.claude-sonnet-5`) with the Anthropic Python SDK (`AnthropicBedrockMantle`) | The best model the org's SCP allows in this account (see Q7). The Messages API gives adaptive thinking, effort and prompt caching directly, with typed errors. The model ID is configurable so we can move to Claude Opus 5.5 if the SCP is relaxed. |
| D10 | Knowledge Base vector store: **Amazon S3 Vectors** | Pay-per-use, with no idle minimum cost. OpenSearch Serverless is documented as the alternative for the RSA. |
| D11 | OPA library starts from the **starter policy set** (§17 Q5) | No organisation-specific baseline yet. The library is extensible per client. |
| D12 | **Default naming and tagging convention** (§16), defined as data in `config/naming.yaml` | No organisation standard yet. Names are generated deterministically by the Assembly tool, never chosen by the LLM. Replacing the standard means editing one file. |

---

## 3. Component overview

The table below maps each box in the reference diagram to what we build.

| Diagram box | Implementation | Code location |
|---|---|---|
| API Layer | API Gateway (REST) + Lambda handlers | `src/api/`, `infra/api.tf` |
| Storage & Extraction | S3 artifacts bucket; ingest Lambda (file checks, PDF rendering, normalisation); extraction Lambda (Claude on Bedrock, multimodal); Bedrock Guardrail | `src/ingest/`, `src/extraction/`, `infra/storage.tf`, `infra/ingest.tf`, `infra/extraction.tf` |
| Architecture IR | JSON Schema + semantic validator | `src/ir/` |
| Bedrock AgentCore | One AgentCore Runtime with the orchestrator and 4 agents (Strands) | `src/agents/`, `infra/agentcore.tf` |
| Terraform Generation tools (7) | Deterministic Python tools called by the Generation agent | `src/tools/` |
| Terraform Module Knowledge Base | Bedrock Knowledge Base over S3 module docs, with an S3 Vectors index | `modules/*/README.md`, `infra/kb.tf` |
| Approved Module Registry | `registry/index.json` in S3, built from `modules/*/module.json` | `modules/`, `scripts/publish_modules.py` |
| Step Functions | Standard workflow | `infra/workflow.tf`, `infra/workflow.asl.json` |
| Validate Terraform | CodeBuild project (plan, OPA/conftest, tflint, checkov) | `src/validation/buildspec.yml` |
| DynamoDB | `jobs` table | `infra/jobs.tf` |
| Review IR | Review Lambda (email, task token, applying the review) and the review API routes | `src/review/`, `src/api/`, `infra/review.tf` |
| SNS | `review-and-approval` topic (KMS-encrypted), with email subscriptions from `notification_emails` | `infra/notifications.tf` |
| S3 (Object Lock) | Evidence bucket (governance mode in the PoC), written only by the evidence recorder (§13.1) | `infra/storage.tf`, `src/evidence/` |
| OPA Policy Library | Rego plus human-readable metadata, shared by the Standards agent and CodeBuild | `policies/` |
| Bedrock Guardrails | Prompt-attack filter on text extracted from diagrams | `infra/extraction.tf` |

---

## 4. End-to-end workflow (Step Functions)

```mermaid
stateDiagram-v2
    [*] --> Ingest
    Ingest --> Extract
    Extract --> ReviewIR: email sent (SNS)
    ReviewIR --> ExecuteAgents: engineer submits reviewed IR
    ReviewIR --> Rejected: engineer rejects / timeout
    state ExecuteAgents {
        [*] --> Agents: orchestrator runs agents 1-4
        Agents --> Validate: attempt n (CodeBuild)
        Validate --> Agents: failed, repairable, n < 3
        Validate --> [*]: passed / stop
    }
    ExecuteAgents --> PackageTerraform: succeeded
    PackageTerraform --> Approval: registry gate passed (email sent)
    PackageTerraform --> NeedsAttention: registry gate failed (email sent)
    ExecuteAgents --> NeedsAttention: needs attention / failed (email sent)
    Approval --> Approved
    Approval --> Rejected
    Approved --> [*]
    Rejected --> [*]
    NeedsAttention --> [*]
```

| State | Type | What it does | Output (S3, under `jobs/<job_id>/`) |
|---|---|---|---|
| **Ingest & Preprocess** | Lambda | Claims the job (see below). Reads the exact uploaded object version. Checks size (≤ 10 MB) and the real type from magic bytes (PNG, JPEG or PDF; the file name is ignored). Computes SHA-256. Renders PDF page 1 with PDFium, or decodes the image with Pillow (only the detected format, decompression-bomb limit 50 MP). Writes a fresh RGB PNG, longest side ≤ 1568 px (configurable) and ≤ 3.75 MB (Bedrock's per-image limit). A file that fails a check marks the job `FAILED` with a reason code. | `input/normalized.png`, `input/ingest.json` (hashes, type, size, page count, dimensions) |
| **Record intake evidence** | Lambda | Seals the original diagram, the normalised PNG and a request snapshot in the evidence bucket, verified by SHA-256 (§13.1). Failure marks the job `FAILED` (stage `evidence`). | evidence bucket: `input/…`, `intake/job.json`, `manifest/01-intake.json` |
| **Diagram Extraction** | Lambda | Sends the normalised PNG (exact version, SHA-256 checked) and the deployment parameters to Claude with one tool, `record_architecture`, whose schema is derived from the IR schema (groups, resources, links, questions; `origin` fixed to `diagram`). `tool_choice: auto` plus an explicit instruction to call it: newer Claude models (e.g. Opus 5.5, Sonnet 5.5) reject forced tool choice. The handler sets `ir_version`, `job_id`, `stage`, `source` and `deployment` itself. Validates against the schema and semantic rules and, on errors, sends them back once as a `tool_result` for a corrected call. Then runs every text field through `ApplyGuardrail`. Marks the job `EXTRACTED`. | `ir/extracted.json`, `ir/extraction.json` (model, attempts, token usage, request ids, warnings) |
| **Review IR** | Lambda + `.waitForTaskToken`, then Lambda | `ReviewIR` stores the task token on the job, marks it `AWAITING_REVIEW` and publishes the review email (§6.1). It waits up to `review_timeout_days` (7). `POST /jobs/{id}/review` resumes it; `CompleteReview` then sets the job `REVIEWED` or `REJECTED`, and `RecordReviewEvidence` seals the review (§13.1). On timeout, `MarkReviewTimedOut` sets `REJECTED` with reason `review_timeout`. | `ir/reviewed.json` (accepted), `ir/review.json` (the decision record) |
| **Execute Multi-Agent Workflow** | Lambda + `.waitForTaskToken` | The generation Lambda (`src/generation/handler.py`, action `start`) marks the job `GENERATING` and invokes the AgentCore Runtime with `{job_id, execution_arn, task_token}`. The runtime (`src/agents/runtime.py`) claims the job once per task token, starts the orchestrator in the background and returns at once; the session reports HealthyBusy while it runs, and it sends a Step Functions heartbeat every minute. Repairs happen inside the orchestrator (§8.1), each attempt validated in CodeBuild. At the end the runtime records `generation` on the job (status, summary, next steps, attempts, and the exact file versions to seal) and calls `SendTaskSuccess`, or `SendTaskFailure` if the job couldn't run. | `analysis/*.json`, `ir/enriched.json`, `terraform/attempt-<n>/`, `validation/attempt-<n>/`, `runs/job.json` |
| **Generate (Package) Terraform** | Lambda (`PackageTerraform`, `src/registry_gate/`) | **Registry gate.** Runs after the agents report success, before any evidence is sealed. It trusts nothing the agents recorded: it lists the passed attempt's folder itself and parses every `.tf` file with an HCL parser (python-hcl2). It checks: only the files the engine writes; only `terraform`, `provider`, `variable`, `output`, `locals` and `module` blocks (no `resource`, no `data`, since some data sources run programs at plan time, no `import`/`moved`/`removed`/`check`, no backend or cloud settings); only `hashicorp/aws` with an upper-bounded version; every module `source` exactly an approved registry entry at its pinned version, not withdrawn, with no `version` argument; each module zip used still has its published SHA-256; validation passed, and Terraform's own reading of the configuration (the plan's `configuration`) has the same module calls and no root resources. It reads the registry index directly and shares no code with the generator. If it passes, it writes a deterministic zip of the `.tf` files (sorted, fixed timestamps: the same files always give the same SHA-256) and a manifest of every file's hash and S3 version, records `package` on the job and adds the files to the evidence list. If it fails, the outcome becomes `needs_attention` (reason `registry_gate`) and the email lists the problems. A fault that isn't the Terraform's fails the job (stage `registry_gate`). | `package/attempt-<n>/gate.json` (always), `terraform.zip`, `manifest.json` |
| **Validate Terraform** | CodeBuild, started by the orchestrator's `validate_terraform` tool (`src/validation/client.py`) | The build (`src/validation/run.py`, the read-only plan role) downloads the attempt and runs `init`, `validate`, `plan -out`, `show -json` and the OPA policies (`tools.validation`, the same code as local runs). tflint and checkov are not run yet. | `validation/attempt-<n>/report.json`, `plan.json`, `plan.txt` |
| **Outcome** | Choice, then Lambda | On `succeeded` and a passed registry gate, `RecordValidationEvidence` seals the validated Terraform, plan and checks, and the gate report, zip and manifest; on `needs_attention` or `failed`, `RecordClosureEvidence` seals the job report and last checks. Then the generation Lambda (action `complete`) sets `GENERATED`, `NEEDS_ATTENTION` or `FAILED` and emails the outcome once. (Repairs are decided by the orchestrator, §8.1, not by a Choice state.) | evidence: `manifest/03-validation.json` or `manifest/05-closure.json` |
| **Human Approval** | Lambda + `.waitForTaskToken` | Sends the approval email with a summary and links. | (waits) |
| **Record Decision** | Lambda | Writes the decision JSON, which includes the SHA-256 of the approved Terraform zip, and updates DynamoDB. Then calls the evidence recorder for the `decision` checkpoint (§13.1). | `approval/decision.json` |

Job status in DynamoDB moves through: `CREATED → INGESTED → EXTRACTED → AWAITING_REVIEW → REVIEWED → GENERATING → GENERATED | NEEDS_ATTENTION | FAILED` (or `REJECTED` at review). `GENERATED` means the Terraform passed validation and the registry gate and is packaged. Until the approval step is built, the workflow ends at `GENERATED`; it will then continue to `AWAITING_APPROVAL → APPROVED | REJECTED`.

**Starting a job and ingest idempotency.** S3 sends `Object Created` events to EventBridge (the artifacts bucket has EventBridge notifications on). The rule starts one execution per event, so duplicate events or a repeated upload can start more than one execution for a job. The Ingest Lambda therefore **claims** the job first: a conditional update that only succeeds while the job is `CREATED` and not yet claimed by another execution (`execution_arn`). A claim by the same execution succeeds again, so Step Functions retries are safe. Executions that lose the claim end as `Ignored`. Only the first upload of a job is processed, and a `FAILED` job is never re-ingested: the user creates a new job. If the Lambda fails unexpectedly, a `MarkFailed` state records `failure: {code: internal_error, message: <error name>, stage: ingest}` on the job, but only if this execution owns it.

A job's `failure` field (`{code, message, stage}`), its `ingest` results and its `extraction` summary are returned by `GET /jobs/{id}`. Ingest failure codes are `unsupported_file_type`, `file_too_large`, `invalid_image`, `image_too_large`, `invalid_pdf` and `internal_error`. Extraction failure codes are `extraction_invalid` (still invalid after the correction round), `model_refused`, `extraction_truncated` (output hit the token limit), `model_request_rejected`, `prompt_attack_detected` (the message names the fields) and `internal_error`.

**Extraction details.** The tool is *not* sent with `strict: true`: Bedrock compiles strict schemas into a grammar and rejects this one as too large (tested on 2026-12-03, also with a flattened variant), so validation in code plus one correction round enforces the schema instead. The call uses adaptive thinking, effort `high` (configurable), streaming, and prompt caching, so the correction round re-reads the cached prompt and image. Extraction is idempotent: if a Step Functions retry finds the job already `EXTRACTED` by the same execution, it returns the stored result without calling the model again. Throttling and timeouts raise, and the workflow records `internal_error`. Each attempt's validation error codes are kept in `ir/extraction.json` (`attempt_log[].error_codes`), so a correction round can be explained afterwards.

**Review details.** The review is applied by the server, not trusted from the reviewer (`src/api/review.py`):
- `ir_version`, `job_id`, `source` and `deployment` can't change (a different deployment is a new job); `stage` becomes `reviewed`; `review.reviewed_by` is the caller's IAM identity from the request signature.
- A group, resource or link that is new or differs from the extraction (ignoring origin and confidence) becomes origin `engineer` with confidence 1.0. Unchanged items keep the extraction's origin and confidence, so model output can't be relabelled as the engineer's.
- Questions from the extraction can't be removed or change severity. Answers can be written into the IR or passed separately (`answers`); every answered question records `answered_by`.
- The result must pass the validator at stage `reviewed`: no `unknown` items, every blocking question answered, required parents present.

Exactly one review counts. The API first **claims** the job (a conditional write of `review_submission`, only while it is `AWAITING_REVIEW` with the stored token), then writes `ir/reviewed.json` and `ir/review.json`, then calls `SendTaskSuccess`. A failure after the claim releases it, so the reviewer can retry; a closed task (timed out) returns `409 review_closed`. `SendTaskSuccess` has no IAM resource type, so the API role holds it on `*`: the secret task token, never returned by the API, is what authorises a resume. Separation of duties (requester ≠ reviewer) is not enforced in the PoC.

### Why the agent call is asynchronous

An agent run (4 agents plus tool calls) can take longer than Lambda's 15-minute limit. The invoker Lambda therefore only *starts* the AgentCore session and passes it the Step Functions task token. The runtime reports back with `SendTaskSuccess`/`SendTaskFailure`. A heartbeat timeout (30 min) catches hung runs.

---

## 5. API

| Method & path | Auth | Purpose |
|---|---|---|
| `POST /jobs` | IAM (SigV4) | Body: `{filename, deployment: {...}}`. `deployment` is validated against the IR schema's `deployment` definition, and `filename` must end in `.png`, `.jpg`/`.jpeg` or `.pdf`. Creates the job (`CREATED`, requester = caller's IAM ARN) and returns `201 {job_id, status, upload: {url, fields, key, max_bytes, expires_in}}`: a **presigned S3 POST**, valid for 15 min. |
| *(S3 upload)* | presigned | The client sends a multipart form POST to `upload.url` with every `upload.fields` entry plus `file`. The diagram lands at `jobs/<job_id>/input/diagram.<ext>`. An S3 → EventBridge rule (`a2i-diagram-uploaded-rule`, key pattern `jobs/*/input/diagram.*`) then starts the state machine. |
| `GET /jobs/{id}` | IAM | Status, timestamps, deployment, attempt count and artifact links. `404` if the job doesn't exist. |
| `GET /jobs/{id}/ir` | IAM | `?stage=extracted` (default) or `reviewed`. Returns the exact recorded IR version (SHA-256 checked), its open questions, the review request, and a 15-minute presigned link to the normalised diagram. `409 ir_not_available` if that stage doesn't exist yet. |
| `POST /jobs/{id}/review` | IAM | Body: `{decision: accept\|reject, ir (accept), answers?: {question_id: text}, notes?, reason (reject)}`, up to 1 MB. The reviewer is the caller's IAM identity. Builds and validates the reviewed IR (see *Review details* in §4), stores `ir/reviewed.json` and `ir/review.json`, and resumes the workflow: `202`. `400 invalid_review` / `invalid_ir` list every problem; `409 not_awaiting_review`, `review_in_progress`, `review_closed`. |
| `GET /approvals/{token}` | one-time token | Shows the approval confirmation page with the summary and an Approve/Reject form. |
| `POST /approvals/{token}` | one-time token | Records the decision and resumes the workflow. |

The diagram goes straight to S3 rather than through the API, because API Gateway payloads are limited to 10 MB and base64 adds overhead.

**Why a presigned POST, not a presigned PUT.** A presigned PUT URL only fixes the key, so anyone holding the link could upload a file of any size (up to 5 GB). A presigned POST carries a signed policy that S3 enforces itself:
- `key` must be exactly `jobs/<job_id>/input/diagram.<ext>`;
- `content-length-range` is 1 byte to 10 MB;
- the policy expires after 15 minutes.

Uploads send no encryption headers, so the bucket's default SSE-KMS (the engine key) applies. The upload is signed by the API Lambda's role, which may only write `jobs/*/input/diagram.*`. The extension in the key is only a hint: Ingest still checks the magic bytes (§4).

**Errors** are JSON `{error, message, details?}`: `400 invalid_json`, `400 invalid_request` (with one `{path, message}` per problem), `413 body_too_large` (over 64 KB; 1 MB for a review), `404 not_found`, `500 internal_error` (details only in the logs). Throttling: 10 req/s, burst 20.

A small CLI (`scripts/a2i.py`, run with `uv run`) wraps these calls with SigV4 signing: `submit <file> --env dev --prefix shop --owner team [--wait]`, `status`, `wait`, `ir <job> -o ir.json --diagram d.png`, `review <job> --accept --ir ir.json --answer q_id="..."` and `review <job> --reject --reason "..."`. The API URL comes from `A2I_API_URL`.

---

## 6. Human-in-the-loop email flows

Both emails are published to one SNS topic. Each recipient confirms their subscription once.

### 6.1 Review IR email

- **Subject:** `[A2I] Review needed: <name_prefix>/<env>, job <job_id>`
- **Body:**
  - resource and link counts
  - low-confidence items (< 0.7)
  - the list of blocking and advisory questions, unrecognised items and validator warnings
  - the review deadline
  - the exact CLI commands to fetch the IR and diagram and to accept or reject
- **No links in the email.** The original design had 24-hour presigned links. They were dropped: a URL presigned by a Lambda role stops working when the role's session ends (well before 24 h), and a link in an email works for whoever holds it. Reviewers fetch the IR and the diagram with their own AWS identity (`a2i.py ir`).
- **Diagram text is untrusted.** Labels and questions come from the model; they are flattened to one line, shortened, and the email says to treat them as data.
- **Resume:** `POST /jobs/{id}/review` calls `SendTaskSuccess` with the task token stored on the job.
- **Timeout:** after `review_timeout_days` (7) the job becomes `REJECTED` (reason `review_timeout`).
- **Who can publish:** the topic policy denies `sns:Publish` to every principal except the review Lambda's role, so nobody else can send a genuine-looking review request.

### 6.2 Final approval email

- **Subject:** `[A2I] Approval needed: <name_prefix>/<env>, job <job_id>`
- **Body:**
  - plan summary (resources to add, by type)
  - policy, tflint and checkov results
  - standards findings and risks
  - links to the plan, reports and Terraform zip
  - one **approval link**
- **Approve and reject happen on a confirmation page, not directly from the link.** Corporate email scanners follow links automatically, so a GET-to-approve link would approve jobs nobody looked at. The link opens a page, and the decision is only recorded on POST.
- **Tokens:** each token is random (256-bit), single-use, expires after 72 h, and is stored hashed in DynamoDB.
- **Approver identity (PoC):** the confirmation page asks for the approver's email and a comment, and both are recorded in `approval/decision.json`. Moving to SSO/Cognito is Q3.

---

## 7. Architecture IR

The IR is the contract between every stage. It is defined in [`src/ir/schema.json`](../src/ir/schema.json), with an example in [`src/ir/examples/three_tier_web.json`](../src/ir/examples/three_tier_web.json).

### 7.1 Shape

| Field | Meaning |
|---|---|
| `ir_version` | Schema version (`1.0`). |
| `job_id`, `stage` | Stage is `extracted` → `reviewed` → `enriched`. |
| `source` | Diagram S3 URI, SHA-256, media type, extraction model and timestamp. Links the IR to the exact input. |
| `deployment` | Region, environment, name prefix, AZ count, owner and mandatory tags. These are the deployment parameters from the request. |
| `groups` | Boxes on the diagram that are **not** infrastructure themselves: region, AZ, logical tier, account, other. |
| `resources` | Everything that becomes (or connects to) infrastructure. Each entry has `id`, `type`, `label`, `origin`, `confidence`, `parent`, type-specific `properties`, `evidence` (bounding box and the text read) and `rationale`. |
| `links` | Connections between resources: `kind` (traffic/data/replication/management/logging), protocol, port, direction and confidence. |
| `questions` | Ambiguities the extractor or agents could not resolve. `blocking` questions must be answered before review is accepted. |
| `review` | Who reviewed it, when, and what changed. Required at stage `reviewed` and later. |

### 7.2 Design choices

- **VPCs and subnets are resources, not groups,** because they become infrastructure. Containment is expressed with `parent` (e.g. `ec2 → subnet → vpc`). AZs and tiers are groups because they only shape the layout.
- **`origin` = `diagram | inferred | engineer`.** Extraction produces `diagram`. The Requirements agent adds `inferred` items (security groups, IAM roles, KMS keys, log groups, per-AZ subnets), each with a mandatory `rationale`. Review edits produce `engineer`. This keeps it traceable what the AI added versus what the architect drew.
- **Security groups are usually inferred from links.** Diagrams rarely draw them, but a link like `alb → asg : https/443` defines the ingress rule exactly.
- **`unknown` type.** An unrecognized icon is never guessed. It becomes an `unknown` resource with a blocking question.
- **Text taken from the diagram is data, never instructions.** Labels and notes are stored as data, filtered by Guardrails, and passed to agents in clearly delimited data fields.

### 7.3 Validation layers

1. **JSON Schema** checks structure, enums, patterns and formats, e.g. CIDR syntax, port ranges, RFC 3339 timestamps, and that an `inferred` origin has a `rationale`.
2. **Semantic validator** (`src/ir/validate.py`) runs only on schema-valid IRs. `validate_ir()` returns every issue; `check_ir()` raises on errors and returns warnings. Each issue has a severity, a stable `code` and a JSON Pointer `path`, so it can be shown to the reviewer or fed back to the extractor for a retry.

| Area | Errors (block the next stage) | Warnings (shown to the reviewer) |
|---|---|---|
| Identity & references | `duplicate_id` (one namespace for all ids); `unknown_reference` and `wrong_reference_type` for parents, groups, link ends, question targets and property references (SG `attached_to` / ingress sources / `derived_from_link`, IAM `attached_to` / access targets, KMS `encrypts`, log `source`, alarm `target`); `self_link` | `unknown_reference` from an *answered* question after review, e.g. to an item the engineer removed |
| Containment | `parent_cycle`; `invalid_parent` (subnet→VPC, IGW→VPC, NAT→subnet, SG→VPC, compute/ALB/RDS→VPC, subnet or group, VPC→group); `missing_parent` after review | `missing_parent` at extraction; `regional_resource_in_network` (e.g. S3 drawn inside a VPC) |
| Network | `cidr_not_network` (host bits set, with the fix suggested); `cidr_size` (outside /16–/28); `subnet_outside_vpc`; `subnet_overlap`; `az_region_mismatch` | `nat_not_public`; `rds_in_public_subnet` |
| Settings | `asg_capacity` (min ≤ desired ≤ max) | |
| Stage | `origin_not_allowed_at_stage` (`inferred` only at `enriched`, `engineer` not at `extracted`); `unknown_without_question` (an unrecognized item needs a blocking question); `unresolved_unknown` and `unanswered_blocking_question` after review | |

Security-policy concerns, such as `0.0.0.0/0` ingress or unencrypted storage, are not checked here. They belong to the Standards agent and OPA (§8, §11). The validator only checks that the IR is internally consistent.

---

## 8. Agents (AgentCore Runtime, Strands)

**Model:** Claude Sonnet 5 through the Anthropic Messages API on Bedrock (D9). It is set per stage in config (Terraform `extraction_model_id`, later an agent model setting) rather than hard-coded. Code avoids features that differ between model generations: it doesn't force `tool_choice`, doesn't prefill the assistant turn, and uses adaptive thinking with an explicit effort level. Each agent gets a small system prompt, a narrow tool set and a JSON output contract.

**How the agents are built (`src/agents/`):**
- **Model:** Strands' `AnthropicModel` is given an `AsyncAnthropicBedrockMantle` client, so agents call Claude the same way extraction does. Each request uses adaptive thinking, the agent's effort level and prompt caching (system prompt and tools).
- **Output contract:** a **submit tool** whose input schema is the contract. An answer that fails the schema or the agent's own checks goes back to the model with every problem listed, up to 3 times. An accepted answer ends the run at once. One known model slip is repaired before the checks: in a long answer the model sometimes writes the next parameter inside the previous string (`…</parameter><parameter name="blocking">[]`). The leaked parameters are moved back only when each is a declared, missing property whose value parses; the repair is recorded on the run (`repaired_parameters`).
- **Tools:** model input is checked against each tool's schema, and every tool call is counted against a per-run limit.
- **Data and context:** diagram-derived data goes into the prompt as delimited, escaped data blocks. Context management is off, so the IR never drops out of the conversation.
- **Run records:** every run's tokens, tool calls and rejected answers are saved as `runs/<agent>-<n>.json`.
- **Tests** use a scripted stand-in model, with no AWS access and no cost.

### 8.1 Central AI Orchestrator

The orchestrator is itself a Claude agent (`src/agents/orchestrator.py`) whose tools are the 4 agents ("agents as tools"), plus `validate_terraform`, read-only `read_artifact` / `list_artifacts`, and `submit_job_report`. Claude decides what to run next and, when an attempt fails, whether a repair can work and what the Requirements agent should change.

- **Input:** `{job_id, mode: generate|repair, attempt, errors[]}`. Locally, `scripts/run_job.py` runs a whole job in one call.
- **Generate:** agents 1 to 4 in order, then `validate_terraform`. Each agent's output is validated before the next agent starts.
- **Repair:** the Terraform is made by deterministic tools from the enriched IR. The same IR always gives the same Terraform, so re-running Generation (or Standards) alone can never fix a failure. Every repair is therefore a new enriched IR:
  - **Requirements** re-runs, and automatically receives the failed attempt's errors (or the blocking problems), its own previous additions, and the orchestrator's `guidance`;
  - **Standards** re-checks the new IR, and receives the plan's policy violations;
  - **Generation** makes attempt n+1, then `validate_terraform` checks it.
- **Claude's judgement** decides whether to repair or stop:

  | Failure | Decision |
  |---|---|
  | Missing supporting resource; a policy violation caused by one; blocking problems Generation attributes to `requirements` | repair |
  | Credentials, network or a missing program | stop: `failed` |
  | Blocking problems attributed to the `engineer` or the `engine`; a violation caused by the drawn design; invalid HCL from the tools | stop: `needs_attention` |

- **Code enforces the rules Claude may not break:**
  - the order: each agent needs its inputs;
  - Standards re-checks after every change of the enriched IR, before Generation runs again;
  - at most 3 attempts;
  - no new attempt from an unchanged enriched IR (compared by SHA-256);
  - each attempt is validated before the next;
  - a per-agent run limit;
  - **facts only the engineer can supply stop the job at once.** Each generation-tool problem says who can fix it (`fix_by`): `requirements` if supporting resources can solve it, `engineer` if the reviewed IR lacks a fact the engine must not invent (a VPC or subnet CIDR, a zone, the database engine, ALB path routing, a link's port). The Requirements agent's submission is accepted when only `engineer` problems on drawn resources remain; they are saved as `blocked_by_engineer` in `analysis/dependencies.json`. The orchestrator then refuses every further agent run and accepts only `needs_attention`, so the job stops in minutes rather than retrying what no agent can fix;
  - the reported status must match what happened: `succeeded` only if the last attempt passed, and `failed` only if something couldn't run.
- **Its tools run one at a time** (Strands' sequential executor), so two agents never run together.
- **Never edits files.** Every artifact is written by an agent or the validation step. Earlier versions of re-run outputs are kept in `ir/history/` and `analysis/history/`, and every attempt has its own folders.
- **The job report** goes to `runs/job.json`: status, summary, next steps, every attempt, every agent run with its tokens, and the event log.

### 8.2 Agent contracts

| Agent | Reads | Tools | Writes |
|---|---|---|---|
| **1. Architecture Analysis** | `ir/reviewed.json` | none (pure reasoning) | `analysis/architecture.json`: detected pattern (e.g. 3-tier web), tiers, request/data flows, trust boundaries, assumptions |
| **2. Requirements & Dependency** | reviewed IR, architecture analysis, deployment params | `kb_search` (Module KB), `registry_lookup` | `ir/enriched.json` (adds `inferred` resources with rationale) and `analysis/dependencies.json` (dependency DAG, build order, module selected per resource) |
| **3. Standards & Risk** | enriched IR, dependencies | `list_policies`, `read_policy` (OPA library metadata and Rego) | `analysis/standards.json`: per-resource required settings (e.g. `rds.storage_encrypted = true`), findings (pass / auto-remediated / risk) and a risk register |
| **4. Terraform Generation** | enriched IR, dependencies, standards report | the **7 tools** (§9) | `terraform/attempt-<n>/*.tf` plus `generation.json` (which tool produced which module call, and why), and `analysis/generation/attempt-<n>.json` |

**How agents 1 and 2 are checked (`src/agents/architecture.py`, `src/agents/requirements.py`).**

*Agent 1:* code checks that every id in its analysis exists in the IR and that every resource is placed in a tier.

*Agent 2* only *proposes* additions: `inferred` resources with a rationale, advisory questions, and notes. Code decides whether they are accepted:
- The proposal is merged into the reviewed IR. Nothing already there can change.
- Only supporting types may be added: subnets, gateways, security groups, roles, keys, logs buckets, log groups and alarms. Servers, databases and load balancers can never be added.
- Regional resources may not be given a containing parent.
- The merged IR must pass the validator at stage `enriched`.
- The six generation tools and Assembly are dry-run on it. Any blocking problem rejects the proposal.
- **NAT rule:** in prod, every zone with private app subnets needs its own NAT gateway. In dev and test, a shared NAT gateway is accepted only together with an advisory question about it, so a person decides.

The agent tries proposals with `check_enrichment` before it submits. `analysis/dependencies.json` (the module per resource, the call graph and the build order) comes from the accepted dry run.

**How agent 3 is checked (`src/agents/standards.py`).** Agent 3 reports on the starter policy library (`policies/`, 15 Rego policies, see `policies/README.md`). It gives one finding per policy and applicable resource: `pass`, `auto_remediated`, `risk` or `not_applicable`. Code checks:
- **Coverage:** every policy/resource pair has exactly one finding.
- **Ids and types:** every id exists, and each policy is only applied to resource types it covers.
- **Risk register:** every `risk` finding has a register entry, and every entry has a `risk` finding.
- **Facts code can decide:** a database or server drawn in a public subnet must be a `risk`.

The report is saved with the SHA-256 of each policy it used.

**How agent 4 is checked (`src/agents/generation.py`).** The 7 tools read the job's stored enriched IR themselves. The model chooses when to call them, never what they read, so the Terraform is exactly what the deterministic tools make. Claude reads the decisions and warnings and summarises them for the approver. If generation is blocked, it explains every blocking problem (by id) and names who must fix it: `requirements`, `engineer` or `engine`. Code checks that all 7 tools were called, that the outcome matches what Assembly did, and that every blocking problem is explained exactly once.

**Conflicts with standards.** If the diagram contradicts a policy (e.g. an RDS instance drawn in a public subnet), the Standards agent does **not** silently change the architecture:
- if a secure default exists in the module (e.g. encryption), it's applied and reported as `auto_remediated`;
- if fixing it would change the topology, it's raised as a `risk` and shown prominently in the approval email.

---

## 9. Terraform generation tools (deterministic)

Every tool is plain Python. It takes a slice of the IR plus constraints and returns **module-call specs** (`{module, version, name, inputs}`). Inputs are validated against that module's `module.json` input schema. Constraints from the Standards agent are merged last and cannot be overridden. The LLM picks *which* tool to call and *which* values to pass. The tool decides *what is valid*.

| Tool | IR types handled | Approved modules |
|---|---|---|
| Network | vpc, subnet, internet_gateway, nat_gateway, alb | `network-vpc`, `network-alb` |
| Compute | ec2_instance, autoscaling_group | `compute-ec2`, `compute-asg` |
| Storage | s3_bucket | `storage-s3` |
| Database | rds_instance | `data-rds` |
| Security & IAM | security_group, iam_role, kms_key (plus SG rules derived from links) | `security-sg`, `security-iam-role`, `security-kms` |
| Integration & Observability | cloudwatch_log_group, cloudwatch_alarm, VPC flow logs (later: SQS, SNS, EventBridge) | `obs-cloudwatch` |
| Assembly | none (consumes the other tools' specs) | none |

The Assembly tool:
- generates every resource name and the mandatory tags from `config/naming.yaml` (§16);
- wires module outputs to inputs using the dependency DAG;
- renders `versions.tf` (pinned providers), `providers.tf` (region and `default_tags`), `variables.tf`, `main.tf` and `outputs.tf` with Jinja2 templates;
- runs `terraform fmt`.

---

## 10. Approved Module Registry and Knowledge Base

- **Each module** in `modules/<name>/` contains:
  - `main.tf`, `variables.tf`, `outputs.tf` and `versions.tf`;
  - `README.md`, which is indexed into the Knowledge Base;
  - `module.json` with the name, semver version, IR types it satisfies, JSON Schema of its inputs, outputs, and the secure defaults it enforces;
  - `examples/`.
- **Publishing:** `scripts/publish_modules.py` zips each module to `s3://<registry-bucket>/modules/<name>/<version>.zip` and rebuilds `registry/index.json`. Generated code refers to modules as `source = "s3::https://<bucket>.s3.us-east-1.amazonaws.com/modules/<name>/<version>.zip"`, which is immutable and pinned.
- **Secure defaults live in the modules:** encryption with a customer-managed KMS key, IMDSv2 required, S3 public access block, RDS not publicly accessible, deletion protection in prod, and mandatory tags. Policies then *verify* these. This is defense in depth.
- **Knowledge Base:** a Bedrock Knowledge Base over module READMEs and examples. The Requirements agent uses it to choose a module by meaning ("which module provides an internal ALB?"). It then calls `registry_lookup` to get the exact schema, so it never relies on retrieved text for exact inputs.

---

## 11. Validation and repair loop

The CodeBuild project (`src/validation/buildspec.yml`) uses an image with pinned versions of Terraform, conftest, tflint and checkov.

1. `terraform init` (module sources from the registry bucket) → `fmt -check` → `validate`.
2. `terraform plan -out=tfplan` using a dedicated **plan role** (ReadOnlyAccess plus registry read). It cannot apply. The state backend is local and ephemeral.
3. `terraform show -json tfplan > plan.json`.
4. `opa eval -d policies -i plan.json data.a2i.main` (`tools.policies.evaluate`), using the same Rego the Standards agent read. `violations` fail the step; `warnings` are things only known at apply and are shown in the report.
5. `tflint --recursive` and `checkov -d . --framework terraform`, with a pinned checkov skip-list in `policies/checkov.yaml`.
6. Every result is normalized into `validation/attempt-<n>/report.json`: `{passed, errors: [{source, rule_id, resource, file, line, message}]}`.

**Running it locally:** `src/tools/validation.py` runs the same checks on your machine (`scripts/run_job.py`): steps 1, and with `--plan` steps 2–4. It doesn't yet run `fmt -check`, tflint or checkov. Errors are categorized for the orchestrator:

| Category | Meaning |
|---|---|
| `hcl` | the Terraform doesn't parse or validate |
| `dependency` | an undeclared module or unknown output |
| `plan` | the plan rejected a value |
| `policy` | a policy violation |
| `environment` | credentials, network or a missing program |

The plan needs a value for each variable the attempt declares. If no `certificate_arn` is given, a placeholder ARN is used and recorded in the report, so the plan is never mistaken for the real deployment.

Repair rules:
- At most **3 attempts**. Each attempt is a separate `terraform/attempt-<n>/` folder, so the whole history is kept as evidence.
- Every repair goes through the Requirements agent (§8.1), because the Terraform only changes when the enriched IR does.
- After 3 failures the job becomes `NEEDS_ATTENTION` and an email is sent with the final report.

---

## 12. Security controls

| Risk | Control |
|---|---|
| Prompt injection via diagram text | Bedrock Guardrails (`ApplyGuardrail`, prompt-attack filter) on all extracted text. Diagram text is treated as data and passed in delimited fields. Agents have no tools that can change anything outside the job's S3 prefix. |
| Invented resources or modules | Registry-only tools, the registry gate in the Package step, and module input schemas. |
| Insecure defaults | Secure-by-default modules, Standards constraints, then OPA, checkov and tflint at validation. |
| Over-privileged components | One IAM role per Lambda, AgentCore Runtime and CodeBuild, scoped to the needed prefixes and actions. The plan role is read-only. Nothing in the engine has write access to target infrastructure. |
| Tampering with evidence | Evidence bucket with versioning and Object Lock (governance, 90 days in the PoC). A single writer role, conditional (no-overwrite) writes, SHA-256-verified copies, per-checkpoint manifests, and a decision record bound to the hash of the approved code (§13.1). |
| Data at rest / in transit | SSE-KMS (one engine CMK) on S3, DynamoDB, SNS and logs. TLS only (`aws:SecureTransport` deny). |
| Email link abuse | Single-use, hashed, expiring tokens. Decisions only on POST. Approver identity recorded. |
| Malicious uploads | Presigned POST policy fixes the key and enforces ≤ 10 MB at S3. Then magic-byte checks, PDF rendered to an image in an isolated Lambda, and only rendered PNGs sent to the model. |

---

## 13. Data stores

**DynamoDB `a2i-jobs`** (partition key `job_id`):
- status, created/updated timestamps, requester;
- deployment parameters;
- current attempt;
- artifact keys;
- task tokens for review/approval (hashed approval token, expiry);
- the decision.

**S3 buckets:**

| Bucket | Contents | Settings |
|---|---|---|
| `a2i-artifacts-<acct>-<region>` | Working files per job | Versioned, engine KMS key; current files expire after 90 days, old versions after 30 |
| `a2i-evidence-<acct>-<region>` | Sealed copies of the diagram, IR, plan, reports, Terraform zip and decision (§13.1) | Versioned, engine KMS key, Object Lock (GOVERNANCE, 90 days); nothing expires |
| `a2i-registry-<acct>-<region>` | Module zips, `index.json`, KB source docs, policy bundle | Versioned, engine KMS key |

The engine's own Terraform state uses an S3 backend with native locking (`use_lockfile = true`) in a separate, manually bootstrapped state bucket.

### 13.1 Evidence recording

The evidence bucket holds the trusted, unalterable record of each job. The artifacts bucket is the engine's workspace, where files get overwritten (e.g. on each repair attempt) and eventually expire. Evidence is a **sealed copy taken at each checkpoint**.

**Mechanism.** A single Lambda, `a2i-record-evidence-fn` (`src/evidence/recorder.py`), is called by Step Functions at each checkpoint with `{job_id, execution_arn, checkpoint}`. It reads the job record and refuses to run for a job owned by another execution. For each file the checkpoint covers it:
1. **Copies** the exact object version server-side from the artifacts bucket to the **same key** in the evidence bucket with S3 `CopyObject`. Data never leaves S3.
2. **Writes only if absent:** a conditional write (`If-None-Match: *`). S3 refuses a second write to the same key (`412 PreconditionFailed`) instead of creating a new version.
3. **Verifies integrity:** asks S3 for a SHA-256 checksum of the copy and compares it with the hash recorded when the file was produced (e.g. by Ingest). On mismatch, the job fails.
4. **Writes a manifest,** `jobs/<job_id>/manifest/<seq>-<checkpoint>.json`, one per checkpoint, listing each file's key, source and evidence version IDs and SHA-256, plus the checkpoint, sequence, time and execution ARN. A single growing manifest can't be rewritten under Object Lock, so each checkpoint gets its own.
5. **Records it on the job:** `evidence.<checkpoint> = {manifest_key, manifest_version_id, files, recorded_at}`, returned by `GET /jobs/{id}`.

Small JSON documents that don't exist in the artifacts bucket (e.g. the request snapshot) are written the same way: conditional `PutObject` with a SHA-256 checksum, and deterministic content so a retry produces identical bytes.

**Retries are safe.** If a key already exists (an earlier attempt got that far), the existing object's checksum must equal the expected one. If it does, recording continues; if not, it's treated as tampering (`EvidenceMismatch`) and the job fails. An existing manifest is accepted only if it lists the same files and hashes.

**Failure handling.** If recording fails, the workflow's `EvidenceFailed` state marks the job `FAILED` with `failure: {code: evidence_not_recorded, message: <error name>, stage: evidence}`. A job never moves past a checkpoint without its evidence.

The bucket's default retention locks each object the moment it is written. No per-object lock call is needed.

**Checkpoints:**

| Checkpoint | Workflow state | Evidence recorded |
|---|---|---|
| `intake` | `RecordIntakeEvidence`, after Ingest & Preprocess | `jobs/<id>/input/diagram.<ext>` (the exact uploaded version), `jobs/<id>/input/normalized.png`, and `jobs/<id>/intake/job.json`: a snapshot of the request (requester, time, filename, deployment parameters) and the ingest results |
| `review` | `RecordReviewEvidence`, after `CompleteReview` | `ir/extracted.json` (what the engineer was shown), `ir/review.json` (decision, reviewer identity and time, answers, changes, warnings or the rejection reason), `ir/reviewed.json` (if accepted), and `review/job.json` (the job's review request and review) |
| `validation` | `RecordValidationEvidence`, after the agents succeed and the registry gate passes | the validated Terraform, `plan.json`, `plan.txt`, the validation report, the analyses, and the gate's `package/attempt-<n>/gate.json`, `terraform.zip` and `manifest.json` |
| `decision` | Record Decision | Terraform zip and its file-hash manifest, `analysis/*.json`, `approval/decision.json` |

For failed jobs (`REJECTED`, `NEEDS_ATTENTION`), the last validation report and the reason are recorded under a `closure` checkpoint, so failed jobs leave a trail too. A job stopped by the registry gate also seals its `gate.json` there.

**Binding the approval to the code.** `decision.json` contains the SHA-256 of the Terraform zip the approver was shown. Approval therefore covers exactly those bytes, and any later change to the code would not match the approved hash.

**Safeguards:**

| Safeguard | How |
|---|---|
| Single writer | The bucket policy statement `DenyWritesExceptEvidenceRecorder` denies `s3:PutObject` to every principal whose `aws:PrincipalArn` isn't the `a2i-record-evidence-fn` role, administrators included. Other components get read access at most. |
| No overwrite | Conditional writes, plus versioning: any later version would leave the original version locked and visible. |
| No deletion | Object Lock default retention. GOVERNANCE (PoC) can be bypassed only by principals with `s3:BypassGovernanceRetention`. COMPLIANCE (production) cannot be bypassed by anyone. |
| Same encryption | Both buckets use the engine KMS key, so copies satisfy the bucket's encryption-key policy without re-encryption. |
| Traceability | Every generated AWS resource carries `A2IJobId` (§16.2), which points to `evidence/jobs/<job_id>/`. |

**Why not S3 replication?** Replication copies every object, including temporary files and failed attempts. It runs in the background, so a later step couldn't be sure the evidence exists yet, and it can't write manifests or check checksums. Explicit copies at checkpoints are selective, synchronous and verifiable.

**When it is built:**
- `intake`: built with Ingest (the recorder, the single-writer policy and the workflow state);
- `review`: built with the review flow (Milestone 1);
- `validation`, `decision` and `closure`: with the approval flow (Week 5). Each adds a plan to `PLANS` in the recorder and a workflow state; the mechanism doesn't change.

---

## 14. Repository layout

```
infra/                 Terraform for the engine itself (+ bootstrap/ for the state bucket)
src/
  api/                 API Lambda handlers
  ingest/              Ingest Lambda: file checks, PDF rendering, normalised PNG
  extraction/          Extraction Lambda: Claude on Bedrock, IR tool schema, prompts, guardrail screening
  ir/                  schema.json, validate.py, examples/
  agents/              Strands orchestrator + 4 agents (AgentCore entrypoint)
  tools/               7 deterministic generation tools + Jinja2 templates
  validation/          CodeBuild buildspec + report normalizer
  review/              Review Lambda: review email, task token, applying the submitted review
  notifications/       Approval page (later)
  evidence/            Evidence recorder Lambda (verified checkpoint copies + manifests)
  generation/          Generation Lambda: starts the agents, sets the final status, outcome email
  registry_gate/       Registry gate Lambda: independent checks of the Terraform, zip + manifest
modules/               Approved modules (each with module.json)
policies/              OPA/Rego + metadata + checkov config
config/                naming.yaml (naming and tagging convention)
samples/               Engineer-provided diagrams (+ expected IR)
scripts/               a2i CLI, publish_modules.py, build_lambda.sh (Linux arm64 packages)
tests/                 Unit + golden tests (diagram → expected IR → expected plan)
docs/                  This design, runbook, playbook
```

---

## 15. Timeline mapping

| Week | Build | Exit criterion |
|---|---|---|
| 1 | This design, IR schema, repo scaffold, state bootstrap | Design agreed. IR schema frozen at v1.0. |
| 1–2 | Intake API, ingest, extraction, Guardrail, semantic validator, review email and API | **Diagram → reviewed IR, end to end** |
| 2–3 | Approved modules (core 3-tier), `module.json` schemas, registry publish, KB | Modules pass their own tflint/checkov. |
| 3–4 | Orchestrator, 4 agents, 7 tools, AgentCore deploy | **Terraform generated from approved modules** |
| 4–5 | CodeBuild validation, OPA library, repair loop | |
| 5 | Step Functions wiring, approval email and page, decision record | **Full pipeline with validation, repair and approval** |
| 5–6 | Golden tests on the sample diagrams, playbook, RSA packaging | **Tested, packaged RSA** |

---

## 16. Naming and tagging convention

This default applies until an organisation standard is supplied (D12). It is defined as data in `config/naming.yaml`, which is built with the modules in Weeks 2–3. Three things follow it:
- the **Assembly tool** renders every name from it;
- **approved modules** validate the `name` input they receive;
- an **OPA policy** rejects any plan whose names or tags don't follow it.

### 16.1 Generated (workload) resources

**Base pattern:** `{prefix}-{env}-{component}-{type}`. Everything is lowercase with hyphens only. Putting the type last means resources sort by application, then environment.

| Part | Source | Example |
|---|---|---|
| `prefix` | `deployment.name_prefix`: 2–12 chars, no leading, trailing or double hyphens | `shop` |
| `env` | `deployment.environment` | `dev` |
| `component` | The IR resource `id`, with type words removed and `_` turned into `-`. Omitted when nothing is left (`igw` → `shop-dev-igw`). It depends on the id alone, never on how many resources of the type exist, so adding a second one later never renames the first. | `alb_web` → `web` |
| `type` | Fixed code: `vpc` `snet` `igw` `nat` `rt` `alb` `tg` `ec2` `asg` `lt` `rds` `sg` `role` `kms` `log` `alarm` | `alb` |

Examples from `src/ir/examples/three_tier_web.json`:

| IR id | AWS name |
|---|---|
| `vpc_main` | `shop-dev-main-vpc` |
| `subnet_public_a` | `shop-dev-public-a-snet` |
| `igw` | `shop-dev-igw` |
| `alb_web` | `shop-dev-web-alb` |
| `asg_app` | `shop-dev-app-asg`, with launch template `shop-dev-app-lt` |
| `rds_main` | `shop-dev-main-rds` |
| inferred app security group / role | `shop-dev-app-sg` / `shop-dev-app-role` |

**Exceptions** where AWS rules require a different shape:

| Resource | Pattern | Example | Reason |
|---|---|---|---|
| S3 bucket | `{prefix}-{env}-{component}-{account_id}-{region}` | `shop-dev-assets-123456789012-us-east-1` | Bucket names are globally unique |
| KMS key | alias `alias/{prefix}-{env}-{component}` | `alias/shop-dev-data` | Keys are named only through aliases |
| CloudWatch log group | `/{prefix}/{env}/{component}` | `/shop/dev/app` | Path-style convention |
| EC2 instance | `Name` tag only | `shop-dev-bastion-ec2` | Instances have no name field |

**Length limits.** If a name exceeds its AWS limit (ALB and target group 32 chars; IAM role 64; RDS and S3 63), the `component` part is truncated and a 4-character hash of the full untruncated name is appended, e.g. `shop-prod-custo-7f3a-alb`. This is deterministic: the same input always gives the same name, so re-runs never rename resources.

### 16.2 Mandatory tags

The engine sets these on every generated resource. Users may add more tags through `deployment.tags`, but cannot override these. The IR schema rejects these keys and any `aws:`-prefixed key in `deployment.tags`.

| Tag | Value | Purpose |
|---|---|---|
| `Name` | the generated name | Console display |
| `Application` | `prefix` | Cost allocation |
| `Environment` | `env` | Cost allocation, environment-specific policy |
| `Owner` | `deployment.owner` (required) | Accountability |
| `CostCenter` | `deployment.tags.CostCenter` (required) | Chargeback |
| `ManagedBy` | `terraform` | Don't edit by hand |
| `GeneratedBy` | `arch-to-infra-engine` | Identifies engine-built infrastructure |
| `A2IJobId` | job ID | Links the resource to its diagram, IR, plan and approval record |
| `A2IResourceId` | IR resource id | Links the resource to the exact element on the diagram |

### 16.3 The engine's own resources

These use the same scheme with prefix `a2i` and no `env`, since the engine runs once per account. Examples:
- `a2i-tfstate-<account>-<region>` (existing state bucket);
- `a2i-artifacts-<account>-<region>`;
- `a2i-jobs` (DynamoDB);
- `a2i-extract-fn` (Lambda).

---

## 17. Open questions

| # | Question | Proposed default |
|---|---|---|
| Q1 | ~~Vector store for the KB~~ | **Resolved:** S3 Vectors for the PoC (D10). |
| Q2 | Which account and region should `terraform plan` run against? | The same sandbox account, us-east-1, with a read-only plan role. |
| Q3 | How should approvers be identified? | PoC: email entered on the confirmation page. Later: Cognito/SSO. |
| Q4 | Object Lock mode and retention. | Governance mode, 90 days (still removable by an admin in the sandbox). |
| Q5 | ~~Policy baseline~~ | **Resolved:** use this starter set (D11): encryption at rest (CMK), no public RDS, no `0.0.0.0/0` ingress except ALB on 80/443, IMDSv2, S3 public access block, required tags, multi-AZ RDS in prod, flow logs on, log retention ≥ 90 days. |
| Q6 | PDF handling. | Page 1 only in the PoC. Multi-page later. |
| Q7 | ~~Which Claude model~~ | **Resolved (2026-11-24):** an org SCP blocks every Opus and Fable model and the 5.5 generation in this account. Invocable models are Sonnet 5, Sonnet 4.6, Sonnet 4.5 and Haiku 4.5. We use **Sonnet 5** (D9). *Follow-up:* ask the org admins for an SCP exception for Claude Opus 5.5 / Sonnet 5.5 if quality testing shows the need. |
