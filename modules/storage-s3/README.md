# storage-s3

Approved module (DESIGN.md §10). It builds one S3 bucket that is private, encrypted, versioned
and TLS-only, with lifecycle rules. It can also build a **log bucket** that AWS services write to.

**Handles IR types:** `s3_bucket`.
**Used by:** the Storage tool (DESIGN.md §9). The bucket ARN goes to `security-iam-role`, and a
log bucket's name to `network-alb` (`access_logs.bucket`) and to other buckets' `access_logging`.

## How a diagram becomes buckets

For `src/ir/examples/three_tier_web.json`:

| IR | Module call |
|---|---|
| `s3_assets` (`purpose: static_assets`) | `shop-dev-assets-<account>-<region>`, encrypted with `kms_data`, access logs to the log bucket |
| inferred log bucket `s3_logs` | `shop-dev-logs-<account>-<region>`, receives the load balancer's access logs under `alb/web/` and the assets bucket's access logs under `s3/` |

Bucket names are global, so the naming convention adds the account ID and Region (DESIGN.md
§16.1). The module checks that the name really ends in the account and Region it's deployed to.

## What it builds

| Resource | Notes |
|---|---|
| Bucket | Never force-destroyed |
| Ownership controls | `BucketOwnerEnforced`: ACLs are off |
| Public access block | All four settings on |
| Versioning | On; a log bucket may switch it off |
| Default encryption | SSE-KMS with the given key and S3 Bucket Keys; SSE-S3 for a log bucket |
| Lifecycle | Old versions expire (90 days by default), unfinished uploads are removed after 7 days, plus optional expiry and Standard-IA move; and the organisation's Custodian rule |
| Bucket policy | See below |
| Access logging | Optional, to a log bucket |

### Bucket policy

| Statement | Effect |
|---|---|
| `DenyInsecureTransport` | Refuses any request without TLS |
| `DenyOutdatedTls` | Refuses TLS older than 1.2 |
| `DenyNonKmsEncryption`, `DenyOtherKmsKeys` | Refuse uploads that ask for another algorithm or key (KMS buckets). Uploads that ask for nothing get the bucket's key |
| `AllowAlbLogDelivery` | Log bucket: `logdelivery.elasticloadbalancing.amazonaws.com` may write under `<prefix>/AWSLogs/<account>/`, only for this account's load balancers. This is AWS's recommended policy, valid in every Region |
| `AllowS3ServerAccessLogs` | Log bucket: `logging.s3.amazonaws.com` may write under the prefix, only for this account's buckets |

Who may read and write the bucket's data is decided by the IAM roles (`security-iam-role`), not
by this policy.

### Log buckets

AWS writes load balancer access logs and S3 server access logs itself, and supports only
**SSE-S3** for them. A bucket with `log_delivery` is therefore encrypted with SSE-S3 and takes no
KMS key, and every other bucket must have one. A log bucket can't send its own access logs (that
would loop), and its `purpose` must be `logs`.

### Cloud Custodian

The organisation's Cloud Custodian policy adds the lifecycle rule `custodian-multipart-abort` to
every bucket. The module declares it exactly as Custodian writes it, so Terraform and Custodian
don't undo each other's changes.

## Secure defaults

These can't be turned off through inputs:

- **No public access and no ACLs.**
- **Encryption with a customer-managed key**, or SSE-S3 only where AWS log delivery requires it.
- **TLS 1.2 or later only.**
- **Versioning on**, except optionally for log buckets, with old versions cleaned up.
- **Never force-destroyed:** a bucket that still holds objects can't be deleted by Terraform.
- **Names** must follow `config/naming.yaml` and end in this account and Region, and the bucket
  carries the mandatory tags.

## Inputs

| Input | Required | Description |
|---|---|---|
| `bucket` | yes | `{name, ir_resource_id, purpose, versioning = true}`. `purpose` is `static_assets`, `application_data`, `logs`, `backups` or `other` |
| `kms_key_arn` | yes, except for a log bucket | Key ARN (`security-kms` output) |
| `log_delivery` | no | `{alb_prefixes = [], s3_access_log_prefixes = []}`; `""` means no prefix |
| `access_logging` | no | `{target_bucket, target_prefix}`; prefix ends in `/` |
| `retention` | no | `{noncurrent_version_expiration_days = 90, current_version_expiration_days, transition_to_standard_ia_days}` |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

The module refuses, before anything is created:

- names outside the convention, or not ending in this account and Region;
- a bucket without a KMS key, or a log bucket with one;
- log delivery on a bucket whose purpose isn't `logs`;
- a log bucket logging itself;
- versioning off for anything but a log bucket;
- `AWSLogs`, or a leading or trailing `/`, in a log prefix;
- Standard-IA earlier than 30 days, or expiry before the move to Standard-IA;
- a key alias in place of a key ARN;
- missing or reserved tags.

## Outputs

`bucket_name`, `bucket_arn`, `bucket_regional_domain_name`.

## Examples

- [`examples/assets`](examples/assets): the assets bucket, encrypted with the data key, with its
  access logs sent to the log bucket.
- [`examples/log-bucket`](examples/log-bucket): the log bucket for the load balancer and S3
  access logs, which deletes logs after a year.

```hcl
module "logs" {
  source = "<registry>/modules/storage-s3/1.0.0.zip"

  bucket       = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs" }
  log_delivery = { alb_prefixes = ["alb/web"], s3_access_log_prefixes = ["s3"] }
  retention    = { current_version_expiration_days = 365, noncurrent_version_expiration_days = 30 }
  tags         = local.tags
}

module "assets" {
  source = "<registry>/modules/storage-s3/1.0.0.zip"

  bucket         = { name = "shop-dev-assets-123456789012-us-east-1", ir_resource_id = "s3_assets", purpose = "static_assets" }
  kms_key_arn    = module.keys.key_arns["kms_data"]
  access_logging = { target_bucket = module.logs.bucket_name, target_prefix = "s3/assets/" }
  tags           = local.tags
}
```

## Cost

S3 Standard storage costs about $0.023 per GB-month in us-east-1, plus requests. Each old version
costs as much as a current object, which is why old versions expire. KMS requests are reduced by
S3 Bucket Keys. Access logs add storage in the log bucket.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

Four checkov checks are skipped in `main.tf`, each with its reason:

- `CKV_AWS_144` (cross-Region replication) and `CKV2_AWS_62` (event notifications): workload
  choices, not defaults.
- `CKV_AWS_18` (access logging): optional, and a log bucket can't log itself.
- `CKV_AWS_145` (KMS encryption): only a log bucket uses SSE-S3, because AWS requires it; every
  other bucket must have a KMS key.

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
