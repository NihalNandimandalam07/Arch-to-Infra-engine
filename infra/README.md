# Engine infrastructure

The main Terraform stack for the engine's own AWS resources. State lives in the bucket created by [bootstrap/](bootstrap/), which must be applied first.

## Current contents

| File | Resources |
|---|---|
| `kms.tf` | Engine KMS key `alias/<prefix>-engine` (yearly rotation), usable by CloudWatch Logs for this account's log groups |
| `storage.tf` | Artifacts bucket (per-job working files, expire after 90 days; sends S3 events to EventBridge) and evidence bucket (Object Lock, default 90-day GOVERNANCE retention; only the evidence recorder may write) |
| `jobs.tf` | DynamoDB `<prefix>-jobs` table (on-demand, engine KMS key, point-in-time recovery, deletion protection) |
| `api.tf` | Engine API: REST API `<prefix>-api` (stage `v1`, IAM auth, access logs, throttling) with `POST /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/ir`, `POST /jobs/{id}/review`; Lambda `<prefix>-api-fn` and its role (incl. `states:SendTaskSuccess` to resume a waiting review), and the account-wide API Gateway logging role |
| `ingest.tf` | Ingest Lambda `<prefix>-ingest-fn` (2 GB, 120 s) and its role: reads uploaded diagrams, writes `normalized.png` and `ingest.json`, updates jobs |
| `workflow.tf` | Step Functions `<prefix>-job-workflow` (Prepare → Ingest → RecordIntakeEvidence → Extract → ReviewIR (waits for the engineer) → CompleteReview → RecordReviewEvidence → Reviewed / ReviewRejected; review timeout → REJECTED; failures recorded on the job with their stage), its role and log group, and the EventBridge rule that starts it when `jobs/*/input/diagram.*` is uploaded |
| `evidence.tf` | Evidence recorder Lambda `<prefix>-record-evidence-fn` and its role: the only principal allowed to write to the evidence bucket (policy in `storage.tf`) |
| `extraction.tf` | Extraction Lambda `<prefix>-extract-fn` (1 GB, 15 min) and its role: calls Claude through the Anthropic Messages API on Bedrock (`bedrock-mantle:CreateInference`), writes `ir/extracted.json` and `ir/extraction.json`; Bedrock Guardrail `<prefix>-diagram-text-guardrail` (prompt-attack filter) and a pinned version of it |
| `review.tf` | Review Lambda `<prefix>-review-fn` (256 MB, 30 s) and its role: stores the task token, marks the job `AWAITING_REVIEW`, sends the review email, and applies the submitted review |
| `notifications.tf` | SNS topic `<prefix>-review-and-approval` (engine KMS key; only the review Lambda may publish; TLS only) and an email subscription per address in `notification_emails` |
| `registry.tf` | Approved Module Registry bucket `<prefix>-registry-<account>-<region>` (DESIGN.md §10): `modules/<name>/<version>.zip`, `registry/index.json`, `kb/`; nothing expires; module zips are write-once (uploads to `modules/` must send `If-None-Match: *`, deletes there are refused) |
| `kb.tf` | Module Knowledge Base `<prefix>-module-kb` (DESIGN.md §10, D10): Bedrock Knowledge Base over `kb/` in the registry bucket, Titan Text Embeddings V2 (1024, float32), S3 Vectors bucket `<prefix>-kb-vectors-<account>-<region>` (engine KMS key) with index `modules` (cosine), fixed 300-token chunks; role `<prefix>-kb-role` limited to `kb/`, Titan V2 and that index. Sync with `scripts/publish_modules.py --kb-id ... --data-source-id ...` |
| `modules/secure_bucket/` | Internal module: versioned, SSE-KMS, public access blocked, ACLs off, TLS only, wrong-key uploads denied, optional Object Lock, optional EventBridge notifications, optional extra policy statements |

Later phases add `agentcore.tf` and others here.

## Usage

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars          # set allowed_account_ids, notification_emails
terraform -chdir=bootstrap output -raw backend_config > backend.hcl
echo 'key = "engine/terraform.tfstate"' >> backend.hcl
terraform init -backend-config=backend.hcl
../scripts/build_lambda.sh api                       # Lambda packages must exist before plan
../scripts/build_lambda.sh ingest
../scripts/build_lambda.sh evidence
../scripts/build_lambda.sh extraction
../scripts/build_lambda.sh review
../scripts/build_lambda.sh generation
../scripts/build_lambda.sh registry_gate
../scripts/build_agents.sh                            # AgentCore runtime + CodeBuild validation code
terraform plan -out=tfplan
terraform apply tfplan
```

## Notes

- **The evidence bucket's Object Lock can't be turned off.** In GOVERNANCE mode, an admin with `s3:BypassGovernanceRetention` can still delete locked objects, which is useful for cleanup in a sandbox. Use COMPLIANCE for production: then nobody, including root, can delete objects before their retention expires.
- **Destroying the evidence bucket requires emptying it first,** which Object Lock blocks until retention has passed (or until a governance bypass is used).
- **The jobs table has deletion protection on.** Turn it off (`deletion_protection_enabled = false`, apply) before a deliberate teardown.
- **Published module zips can't be replaced or deleted,** administrators included (`DenyModuleOverwrite`, `DenyModuleDeletion` in `registry.tf`). A changed module needs a new version. To tear the registry down, remove the `DenyModuleDeletion` statement and apply, then empty and delete the bucket.
- **Organisation tags are ignored:** tagging automation adds `CreatedBy`, `CreatedDate` and `PrincipalId` to some resources after creation (`ignore_tags` in `providers.tf`), so plans don't try to remove them.
- **API Gateway logging role is account-wide.** If the account already has one configured (`aws apigateway get-account`), set `manage_apigw_logging_role = false`. Destroying this stack doesn't unset the account setting.
- **Extraction model and effort** are the variables `extraction_model_id` (default `anthropic.claude-sonnet-5`) and `extraction_effort` (default `high`). The model must be allowed by the organisation's SCP. The Bedrock permission is on the account's projects (`arn:aws:bedrock-mantle:<region>:<account>:project/*`); this endpoint has no per-model IAM resource.
- **The guardrail is used by version.** Changing its configuration replaces `aws_bedrock_guardrail_version` and updates the Lambda's `GUARDRAIL_VERSION` in the same apply.
- **Only the evidence recorder can write to the evidence bucket**, administrators included (`DenyWritesExceptEvidenceRecorder`). Locked objects can still be deleted in GOVERNANCE mode with `--bypass-governance-retention`, for sandbox clean-up.
- **Review emails need a confirmed subscription.** After the first apply (or after adding an address to `notification_emails`), each address gets an "AWS Notification - Subscription Confirmation" email; nothing is delivered until its link is clicked. `terraform output notification_subscriptions` shows `pending confirmation` until then. An unconfirmed subscription can't be deleted by Terraform; AWS removes it after 3 days.
- **Only the review Lambda can publish to the topic** (`OnlyEngineFunctionsPublish`), administrators included, so a test message from the console is refused.
- **Review timeout** is `review_timeout_days` (default 7). It sets both the workflow's wait and the deadline shown in the email.
