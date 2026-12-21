# security-iam-role

Approved module (DESIGN.md §10). It builds one IAM role: who may assume it, exactly what it may
reach, and an instance profile when EC2 instances use it.

**Handles IR types:** `iam_role`.
**Used by:** the Security & IAM tool (DESIGN.md §9). The instance profile goes to `compute-ec2` and
`compute-asg`, and the monitoring role to `data-rds`. VPC flow log roles aren't made here:
`network-vpc` builds its own.

## How a diagram becomes a role

Diagrams don't draw roles. The Requirements agent adds one per workload (`origin: inferred`) and
describes its access as **intents**: a target and a level (`read`, `write` or `read_write`). It
never writes IAM actions itself. The Security & IAM tool looks up each target's ARN and this
module turns the intents into policy statements. For `src/ir/examples/three_tier_web.json`:

| IR | Becomes |
|---|---|
| link `asg_app → s3_assets : https` | role `role_app` with `read_write` on the assets bucket |
| the bucket is encrypted with `kms_data` | use of `kms_data` **only through S3** |
| the app writes logs to `/shop/dev/app` | write access to that one log group |

## What the intents become

| Intent | Statements |
|---|---|
| bucket `read` | `s3:ListBucket` on the bucket; `s3:GetObject`, `s3:GetObjectVersion` on its objects |
| bucket `write` | `s3:PutObject`, `s3:AbortMultipartUpload` on its objects |
| bucket `read_write` | both of the above, plus `s3:DeleteObject` |
| bucket with `prefix` | the same, but only for objects under the prefix, and listing limited to it |
| key `read` | `kms:Decrypt`, `kms:DescribeKey` |
| key `write` | `kms:Encrypt`, `kms:GenerateDataKey*`, `kms:DescribeKey` |
| key `read_write` | all of the above, plus `kms:ReEncrypt*` |
| every key | only when one of `via_services` asks on the role's behalf (`kms:ViaService`) |
| log group | `logs:CreateLogStream`, `logs:PutLogEvents`, `logs:DescribeLogStreams` on that group |

Every statement names its resources exactly. None uses `*`.

## Who may assume the role

| `assumed_by` | Trusted service | Extras |
|---|---|---|
| `ec2` | `ec2.amazonaws.com` | An instance profile of the same name; `AmazonSSMManagedInstanceCore` unless `ssm_access = false`; `CloudWatchAgentServerPolicy` when `cloudwatch_agent = true` |
| `rds_monitoring` | `monitoring.rds.amazonaws.com`, for databases in this account only | `AmazonRDSEnhancedMonitoringRole`; no other access |

**Session Manager is on by default** so instances can be reached without SSH keys or an open port
22. That fits the security groups, which never allow SSH from the internet.

## Secure defaults

These can't be turned off through inputs:

- One trusted service per role, and the monitoring role is limited to this account.
- No `*` resources and no wildcard actions. Access comes only from intents on named resources.
- Keys can be used only through named services.
- Only three AWS managed policies can be attached (those above). Others, such as
  `AdministratorAccess`, can't be attached.
- An optional **permissions boundary** (`permissions_boundary_arn`) caps the role, for
  organisations that require one.
- **Names** must follow `config/naming.yaml`, and every resource carries the mandatory tags.

## Inputs

| Input | Required | Description |
|---|---|---|
| `role` | yes | `{name, description, ir_resource_id, assumed_by, ssm_access = true, cloudwatch_agent = false, max_session_duration = 3600}`. Name ends in `-role`, at most 64 characters |
| `access` | no | `{s3_buckets = [{bucket_arn, level, prefix}], kms_keys = [{key_arn, level, via_services}], log_groups = [{log_group_arn}]}` |
| `permissions_boundary_arn` | no | IAM policy ARN, or null |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

The module refuses, before anything is created:

- names outside the convention;
- a trusted service other than EC2 or RDS monitoring;
- an object ARN (`…/*`) in place of a bucket ARN;
- a prefix with wildcards or a leading `/`;
- a level other than read, write or read_write;
- a key without `via_services`, or a key alias in place of a key ARN;
- a log group ARN with wildcards;
- the same bucket and prefix, key or log group twice;
- access on a monitoring role;
- missing or reserved tags.

## Outputs

`role_arn`, `role_name`, `instance_profile_name`, `instance_profile_arn`. The last two are null
for a monitoring role.

## Example

[`examples/app-server`](examples/app-server) builds the app servers' role from the table above.

```hcl
module "app_role" {
  source = "<registry>/modules/security-iam-role/1.0.0.zip"

  role = { name = "shop-dev-app-role", description = "App servers of the shop dev workload", ir_resource_id = "role_app", assumed_by = "ec2", cloudwatch_agent = true }
  access = {
    s3_buckets = [{ bucket_arn = module.assets_bucket.bucket_arn, level = "read_write" }]
    kms_keys   = [{ key_arn = module.keys.key_arns["kms_data"], level = "read_write", via_services = ["s3"] }]
    log_groups = [{ log_group_arn = module.logs.log_group_arns["log_app"] }]
  }
  tags = { Application = "shop", Environment = "dev", Owner = "platform-team", CostCenter = "1234", ManagedBy = "terraform", GeneratedBy = "arch-to-infra-engine", A2IJobId = "…" }
}
```

## Cost

IAM roles, policies and instance profiles are free.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

No checkov checks are skipped.

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
