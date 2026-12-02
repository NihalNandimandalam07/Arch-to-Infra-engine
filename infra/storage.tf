locals {
  account_id = data.aws_caller_identity.current.account_id
  # S3 naming exception from DESIGN.md §16: <prefix>-<component>-<account>-<region>
  bucket_suffix = "${local.account_id}-${var.region}"

  evidence_bucket_name = "${var.name_prefix}-evidence-${local.bucket_suffix}"
}

# Working files per job: jobs/<job_id>/{input,ir,analysis,terraform,validation}/...
module "artifacts_bucket" {
  source = "./modules/secure_bucket"

  name        = "${var.name_prefix}-artifacts-${local.bucket_suffix}"
  kms_key_arn = aws_kms_key.engine.arn

  current_version_expiration_days    = var.artifacts_expiration_days
  noncurrent_version_expiration_days = 30

  # Uploaded diagrams start the workflow via an EventBridge rule (workflow.tf).
  eventbridge_notifications = true
}

# Write-once audit trail: IR, plan, reports, Terraform zip and approval decision per job.
module "evidence_bucket" {
  source = "./modules/secure_bucket"

  name        = local.evidence_bucket_name
  kms_key_arn = aws_kms_key.engine.arn

  object_lock = {
    mode = var.evidence_lock_mode
    days = var.evidence_retention_days
  }

  extra_policy_json = data.aws_iam_policy_document.evidence_single_writer.json
}

# Single writer (DESIGN.md §13.1): only the evidence recorder may add objects. This also applies
# to administrators. Deletion is governed by Object Lock (GOVERNANCE: only with
# s3:BypassGovernanceRetention; COMPLIANCE: nobody until retention ends).
data "aws_iam_policy_document" "evidence_single_writer" {
  statement {
    sid       = "DenyWritesExceptEvidenceRecorder"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["arn:${data.aws_partition.current.partition}:s3:::${local.evidence_bucket_name}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.evidence_fn.arn]
    }
  }
}
