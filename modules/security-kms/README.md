# security-kms

Approved module (DESIGN.md §10). It builds the customer-managed KMS keys of a workload: each key
with automatic rotation, an alias, and a key policy that grants only what the key needs.

**Handles IR types:** `kms_key`.
**Used by:** the Security & IAM tool (DESIGN.md §9). The key ARNs it outputs go to the
`kms_key_arn` inputs of `network-vpc` (flow logs), `data-rds`, `storage-s3`, `compute-asg`
(EBS volumes) and `obs-cloudwatch`.

## How a diagram becomes keys

Diagrams rarely draw keys. The Requirements agent adds them (`origin: inferred`) because the
policy baseline requires encryption with a customer-managed key (DESIGN.md D11). Each key's
`encrypts` property lists the resources it protects. For `src/ir/examples/three_tier_web.json`:

| Key | Alias | Encrypts | Service access |
|---|---|---|---|
| `kms_data` | `alias/shop-dev-data` | the database, the assets bucket, the app servers' EBS volumes | `autoscaling` |
| `kms_logs` | `alias/shop-dev-logs` | the log groups, including VPC flow logs and the database logs | `cloudwatch_logs` |

All keys of a workload go into one module call.

## What it builds

| Resource | How many | Notes |
|---|---|---|
| KMS keys | one per entry in `keys` | Symmetric, single-Region, rotation on |
| Aliases | one per key | `alias/{prefix}-{env}-{component}` |

## The key policy

Every key policy has the statement AWS recommends, **EnableIAMPolicies**: the account manages and
uses the key through IAM. Without it, a mistake in the policy could leave a key nobody can
manage. Which roles may encrypt and decrypt is then decided by their IAM policies. The
`security-iam-role` module writes those with `kms:ViaService`, so a role can use the key only
through a given service, such as S3 or RDS.

`service_access` adds statements for services that must use the key themselves:

| Value | Statement | Limited to |
|---|---|---|
| `cloudwatch_logs` | CloudWatch Logs may encrypt and decrypt | In this account and Region: log groups named `/{Application}/{Environment}/*` (the naming convention's log group pattern), and the workload's RDS log groups `/aws/rds/instance/{Application}-{Environment}-*` (RDS fixes those names) |
| `autoscaling` | The Auto Scaling service-linked role may use the key and create grants | Grants for AWS resources only (`kms:GrantIsForAWSResource`), so it can attach encrypted volumes and nothing else |

No statement allows a principal outside the account, and the policy lockout safety check is never
bypassed.

**Before the first apply with `autoscaling`:** the service-linked role
`AWSServiceRoleForAutoScaling` must already exist in the account. KMS refuses a key policy that
names a role that doesn't exist. AWS creates the role the first time an Auto Scaling group is
made. To create it yourself:

```bash
aws iam create-service-linked-role --aws-service-name autoscaling.amazonaws.com
```

## Secure defaults

These can't be turned off through inputs:

- **Rotation is always on**, yearly by default. AWS allows 90 to 2560 days.
- **Deletion waits** 7 to 30 days (30 by default), so a deleted key can be recovered in that time.
- **Symmetric, single-Region keys.** There are no multi-Region copies of key material.
- **Least-privilege key policy**, as described above.
- **Aliases** must follow `config/naming.yaml`, and every key carries the mandatory tags.

## Inputs

| Input | Required | Description |
|---|---|---|
| `keys` | yes | Map keyed by IR id of `{alias, description, ir_resource_id, service_access = [], rotation_period_in_days = 365, deletion_window_in_days = 30}` |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets. `Application` and `Environment` also limit the CloudWatch Logs statement |

The module refuses, before anything is created:

- aliases outside the convention, or starting with `alias/aws` (AWS reserves it);
- duplicate aliases;
- any `service_access` value other than `cloudwatch_logs` and `autoscaling`;
- a rotation period outside 90 to 2560 days;
- a deletion window outside 7 to 30 days;
- an empty description;
- missing or reserved tags.

## Outputs

`key_arns`, `key_ids`, `alias_names`, `alias_arns`, all keyed by IR id.

## Example

[`examples/three-tier`](examples/three-tier) builds the two keys in the table above.

```hcl
module "keys" {
  source = "<registry>/modules/security-kms/1.0.0.zip"

  keys = {
    kms_data = { alias = "alias/shop-dev-data", description = "Encrypts the shop dev database, buckets and app server volumes", ir_resource_id = "kms_data", service_access = ["autoscaling"] }
    kms_logs = { alias = "alias/shop-dev-logs", description = "Encrypts the shop dev log groups, including VPC flow logs", ir_resource_id = "kms_logs", service_access = ["cloudwatch_logs"] }
  }
  tags = { Application = "shop", Environment = "dev", Owner = "platform-team", CostCenter = "1234", ManagedBy = "terraform", GeneratedBy = "arch-to-infra-engine", A2IJobId = "…" }
}

module "network" {
  # …
  flow_logs = { log_group_name = "/shop/dev/main-vpc-flow", role_name = "shop-dev-main-vpc-flow-role", kms_key_arn = module.keys.key_arns["kms_logs"] }
}
```

## Cost

Each key costs $1 a month, and each automatic rotation adds $1 a month for the first two
rotations; later rotations are free. Requests cost $0.03 per 10,000, and the first 20,000 a
month are free. A key scheduled for deletion costs nothing.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

Three checkov checks are skipped in `main.tf`: `CKV_AWS_109`, `CKV_AWS_111` and `CKV_AWS_356`.
They read `resources = "*"` as "every resource", but in a key policy `*` means "this key".

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
