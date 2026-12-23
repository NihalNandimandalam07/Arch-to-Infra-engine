# Engine KMS key: encrypts the engine's buckets, and later its DynamoDB table, SNS topic and logs.
# Service-specific grants are added to the key policy as those services arrive.
# S3 and DynamoDB need no statement here: they use the key on behalf of IAM principals whose
# own policies allow it (EnableIAMPolicies), restricted with kms:ViaService.

data "aws_iam_policy_document" "engine_key" {
  statement {
    sid       = "EnableIAMPolicies"
    effect    = "Allow"
    actions   = ["kms:*"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = ["arn:${data.aws_partition.current.partition}:iam::${local.account_id}:root"]
    }
  }

  # CloudWatch Logs encrypts log groups itself, so it needs direct use of the key,
  # limited to log groups in this account and region.
  statement {
    sid    = "AllowCloudWatchLogs"
    effect = "Allow"
    actions = [
      "kms:Encrypt*",
      "kms:Decrypt*",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:Describe*",
    ]
    resources = ["*"]

    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:${data.aws_partition.current.partition}:logs:${var.region}:${local.account_id}:log-group:*"]
    }
  }

  # S3 Vectors maintains and optimises indexes in the background as its own service principal,
  # so it needs Decrypt directly, limited to this account's vector buckets (kb.tf).
  statement {
    sid       = "AllowS3VectorsIndexing"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    principals {
      type        = "Service"
      identifiers = ["indexing.s3vectors.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:s3vectors:${var.region}:${local.account_id}:bucket/*"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "kms:EncryptionContextKeys"
      values   = ["aws:s3vectors:arn", "aws:s3vectors:resource-id"]
    }
  }
}

resource "aws_kms_key" "engine" {
  description             = "Encrypts data for the ${var.name_prefix} diagram-to-infrastructure engine"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = data.aws_iam_policy_document.engine_key.json
}

resource "aws_kms_alias" "engine" {
  name          = "alias/${var.name_prefix}-engine"
  target_key_id = aws_kms_key.engine.key_id
}
