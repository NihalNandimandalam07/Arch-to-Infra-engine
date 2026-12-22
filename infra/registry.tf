# Approved Module Registry (DESIGN.md §10). Holds:
#   modules/<name>/<version>.zip  frozen module code, written once by scripts/publish_modules.py
#   registry/index.json           the catalogue read by registry_lookup and the registry gate
#   kb/                           module documents the Knowledge Base indexes (infra/kb.tf, later)
#   policies/                     the policy bundle for the validation step (later)
#
# Nothing expires: jobs keep pointing at the module versions they were generated with, and
# versioning keeps every past index.json as a record of what was approved when.

locals {
  registry_bucket_name = "${var.name_prefix}-registry-${local.bucket_suffix}"
  registry_modules_arn = "arn:${data.aws_partition.current.partition}:s3:::${local.registry_bucket_name}/modules/*"
}

module "registry_bucket" {
  source = "./modules/secure_bucket"

  name              = local.registry_bucket_name
  kms_key_arn       = aws_kms_key.engine.arn
  extra_policy_json = data.aws_iam_policy_document.registry_write_once.json
}

# Published module versions are immutable, for everyone including administrators. Generated
# code pins "modules/<name>/<version>.zip", so a zip must never change once a job has used it.
data "aws_iam_policy_document" "registry_write_once" {
  # A module zip can only be created, never replaced: every upload must carry
  # "If-None-Match: *", so S3 refuses it (412 Precondition Failed) when the object exists.
  # The zips are small single-part uploads; multipart uploads to modules/ are refused too.
  statement {
    sid       = "DenyModuleOverwrite"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = [local.registry_modules_arn]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Null"
      variable = "s3:if-none-match"
      values   = ["true"]
    }
  }

  # Deleting is refused too: a delete marker would let the same version be uploaded again with
  # different content. To tear the registry down, remove this statement first (README.md).
  statement {
    sid       = "DenyModuleDeletion"
    effect    = "Deny"
    actions   = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
    resources = [local.registry_modules_arn]

    principals {
      type        = "*"
      identifiers = ["*"]
    }
  }
}

output "registry_bucket_name" {
  description = "Approved Module Registry bucket (module zips, index.json, Knowledge Base documents)."
  value       = module.registry_bucket.id
}

output "registry_bucket_arn" {
  description = "ARN of the registry bucket."
  value       = module.registry_bucket.arn
}

output "registry_module_source_prefix" {
  description = "Prefix of the module sources in generated code: <prefix>/<name>/<version>.zip."
  value       = "s3::https://${module.registry_bucket.id}.s3.${var.region}.amazonaws.com/modules"
}
