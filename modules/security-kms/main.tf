# Approved module: security-kms. Customer-managed KMS keys with rotation, an alias each, and a key
# policy that delegates to IAM plus only the service access each key needs. See README.md.

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region

  # Log groups follow /{prefix}/{env}/{component} (config/naming.yaml), and the tags carry the
  # prefix and environment, so CloudWatch Logs may use a key only for this workload's log groups.
  # RDS fixes its own log group names (/aws/rds/instance/<database>/<log>); the workload's
  # databases are named {prefix}-{env}-..., so only theirs match.
  log_group_arns = [
    "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/${var.tags["Application"]}/${var.tags["Environment"]}/*",
    "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/rds/instance/${var.tags["Application"]}-${var.tags["Environment"]}-*",
  ]

  autoscaling_role_arn = "arn:${local.partition}:iam::${local.account_id}:role/aws-service-role/autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"
}

# ---- Key policies ----------------------------------------------------------------------------

data "aws_iam_policy_document" "key" {
  #checkov:skip=CKV_AWS_109:In a key policy, resources = "*" means this key only.
  #checkov:skip=CKV_AWS_111:In a key policy, resources = "*" means this key only.
  #checkov:skip=CKV_AWS_356:In a key policy, resources = "*" means this key only.
  for_each = var.keys

  # The account administers the key through IAM, as AWS recommends: without this statement
  # nobody could manage the key if the other statements were wrong. Which roles may use it is
  # decided by their IAM policies (security-iam-role), limited with kms:ViaService.
  statement {
    sid       = "EnableIAMPolicies"
    actions   = ["kms:*"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${local.account_id}:root"]
    }
  }

  # CloudWatch Logs encrypts log groups itself, so it needs direct use of the key, limited to
  # this workload's log groups.
  dynamic "statement" {
    for_each = contains(each.value.service_access, "cloudwatch_logs") ? [1] : []

    content {
      sid       = "AllowCloudWatchLogs"
      actions   = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
      resources = ["*"]

      principals {
        type        = "Service"
        identifiers = ["logs.${local.region}.amazonaws.com"]
      }

      condition {
        test     = "ArnLike"
        variable = "kms:EncryptionContext:aws:logs:arn"
        values   = local.log_group_arns
      }
    }
  }

  # Auto Scaling launches instances with its service-linked role, which must be able to use the
  # key for encrypted EBS volumes (AWS: "Required KMS key policy for use with encrypted volumes").
  dynamic "statement" {
    for_each = contains(each.value.service_access, "autoscaling") ? [1] : []

    content {
      sid       = "AllowAutoScalingUse"
      actions   = ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:DescribeKey"]
      resources = ["*"]

      principals {
        type        = "AWS"
        identifiers = [local.autoscaling_role_arn]
      }
    }
  }

  dynamic "statement" {
    for_each = contains(each.value.service_access, "autoscaling") ? [1] : []

    content {
      sid       = "AllowAutoScalingGrantsForVolumes"
      actions   = ["kms:CreateGrant"]
      resources = ["*"]

      principals {
        type        = "AWS"
        identifiers = [local.autoscaling_role_arn]
      }

      # Grants only for AWS resources (the volumes), never for arbitrary principals.
      condition {
        test     = "Bool"
        variable = "kms:GrantIsForAWSResource"
        values   = ["true"]
      }
    }
  }
}

# ---- Keys and aliases ------------------------------------------------------------------------

resource "aws_kms_key" "this" {
  for_each = var.keys

  description              = each.value.description
  key_usage                = "ENCRYPT_DECRYPT"
  customer_master_key_spec = "SYMMETRIC_DEFAULT"
  multi_region             = false

  enable_key_rotation     = true
  rotation_period_in_days = each.value.rotation_period_in_days
  deletion_window_in_days = each.value.deletion_window_in_days

  policy                             = data.aws_iam_policy_document.key[each.key].json
  bypass_policy_lockout_safety_check = false

  tags = merge(var.tags, { Name = each.value.alias, A2IResourceId = each.value.ir_resource_id })
}

resource "aws_kms_alias" "this" {
  for_each = var.keys

  name          = each.value.alias
  target_key_id = aws_kms_key.this[each.key].key_id
}
