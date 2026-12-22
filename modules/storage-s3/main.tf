# Approved module: storage-s3. A private, encrypted, versioned S3 bucket with a TLS-only policy,
# lifecycle rules, optional access logging, and optional AWS log delivery. See README.md.

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region

  is_log_bucket = var.log_delivery != null
  use_kms       = var.kms_key_arn != null

  alb_prefixes = local.is_log_bucket ? var.log_delivery.alb_prefixes : []
  s3_prefixes  = local.is_log_bucket ? var.log_delivery.s3_access_log_prefixes : []

  bucket_tags = merge(var.tags, { Name = var.bucket.name, A2IResourceId = var.bucket.ir_resource_id })
}

# ---- Bucket ----------------------------------------------------------------------------------

resource "aws_s3_bucket" "this" {
  #checkov:skip=CKV_AWS_144:Cross-Region replication is a disaster-recovery choice for the workload, not a default.
  #checkov:skip=CKV2_AWS_62:Event notifications are added by the workload when it needs them.
  #checkov:skip=CKV_AWS_18:Access logging is optional (var.access_logging); a log bucket can't log to itself.
  #checkov:skip=CKV_AWS_145:A log bucket uses SSE-S3 because AWS log delivery requires it; every other bucket must have a KMS key (precondition below).
  bucket = var.bucket.name

  # Never delete a bucket that still holds objects.
  force_destroy = false

  tags = local.bucket_tags

  lifecycle {
    precondition {
      # Bucket names are global; ending in this account and Region keeps them unique and shows
      # where a bucket lives.
      condition     = endswith(var.bucket.name, "-${local.account_id}-${local.region}")
      error_message = "bucket.name must end in -<this account ID>-<this Region>."
    }
    precondition {
      condition     = local.is_log_bucket ? var.kms_key_arn == null : var.kms_key_arn != null
      error_message = "A bucket needs kms_key_arn, except a log_delivery bucket, which must use SSE-S3 (no kms_key_arn)."
    }
    precondition {
      condition     = !local.is_log_bucket || var.bucket.purpose == "logs"
      error_message = "Only a bucket with purpose 'logs' can receive log_delivery."
    }
    precondition {
      condition     = var.access_logging == null || !local.is_log_bucket
      error_message = "A log bucket can't send its own access logs (that would loop)."
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "this" {
  bucket = aws_s3_bucket.this.id

  # ACLs off: access is decided by policies only.
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "this" {
  bucket = aws_s3_bucket.this.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "this" {
  bucket = aws_s3_bucket.this.id

  versioning_configuration {
    status = var.bucket.versioning ? "Enabled" : "Suspended"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  bucket = aws_s3_bucket.this.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = local.use_kms ? "aws:kms" : "AES256"
      kms_master_key_id = var.kms_key_arn
    }
    # S3 Bucket Keys cut KMS requests (and cost) by caching a data key per bucket.
    bucket_key_enabled = local.use_kms
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  bucket = aws_s3_bucket.this.id

  rule {
    id     = "retention"
    status = "Enabled"
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }

    noncurrent_version_expiration {
      noncurrent_days = var.retention.noncurrent_version_expiration_days
    }

    dynamic "transition" {
      for_each = var.retention.transition_to_standard_ia_days == null ? [] : [var.retention.transition_to_standard_ia_days]
      content {
        days          = transition.value
        storage_class = "STANDARD_IA"
      }
    }

    dynamic "expiration" {
      for_each = var.retention.current_version_expiration_days == null ? [] : [var.retention.current_version_expiration_days]
      content {
        days = expiration.value
      }
    }
  }

  # The organisation's Cloud Custodian policy adds this rule to every bucket. It is declared here
  # exactly as Custodian writes it, so Terraform and Custodian don't undo each other's changes.
  rule {
    id     = "custodian-multipart-abort"
    status = "Enabled"

    filter {
      prefix = ""
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_logging" "this" {
  count = var.access_logging == null ? 0 : 1

  bucket        = aws_s3_bucket.this.id
  target_bucket = var.access_logging.target_bucket
  target_prefix = var.access_logging.target_prefix

  target_object_key_format {
    partitioned_prefix {
      partition_date_source = "EventTime"
    }
  }
}

# ---- Bucket policy ---------------------------------------------------------------------------

data "aws_iam_policy_document" "this" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this.arn, "${aws_s3_bucket.this.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  statement {
    sid       = "DenyOutdatedTls"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this.arn, "${aws_s3_bucket.this.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "NumericLessThan"
      variable = "s3:TlsVersion"
      values   = ["1.2"]
    }
  }

  # With a KMS key: an upload that names an encryption algorithm must name aws:kms, and one that
  # names a key must name ours. Uploads without these headers get the bucket default (our key).
  # Both conditions must hold: the header is present (Null = false) and has another value.
  dynamic "statement" {
    for_each = local.use_kms ? [1] : []

    content {
      sid       = "DenyNonKmsEncryption"
      effect    = "Deny"
      actions   = ["s3:PutObject"]
      resources = ["${aws_s3_bucket.this.arn}/*"]

      principals {
        type        = "*"
        identifiers = ["*"]
      }

      condition {
        test     = "Null"
        variable = "s3:x-amz-server-side-encryption"
        values   = ["false"]
      }

      condition {
        test     = "StringNotEquals"
        variable = "s3:x-amz-server-side-encryption"
        values   = ["aws:kms"]
      }
    }
  }

  dynamic "statement" {
    for_each = local.use_kms ? [1] : []

    content {
      sid       = "DenyOtherKmsKeys"
      effect    = "Deny"
      actions   = ["s3:PutObject"]
      resources = ["${aws_s3_bucket.this.arn}/*"]

      principals {
        type        = "*"
        identifiers = ["*"]
      }

      condition {
        test     = "Null"
        variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
        values   = ["false"]
      }

      condition {
        test     = "StringNotEquals"
        variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
        values   = [coalesce(var.kms_key_arn, "-")]
      }
    }
  }

  # Load balancer access logs (AWS's recommended policy: the log delivery service principal,
  # limited to this account's load balancers).
  dynamic "statement" {
    for_each = length(local.alb_prefixes) > 0 ? [1] : []

    content {
      sid     = "AllowAlbLogDelivery"
      effect  = "Allow"
      actions = ["s3:PutObject"]
      resources = [
        for p in local.alb_prefixes : "${aws_s3_bucket.this.arn}/${p == "" ? "" : "${p}/"}AWSLogs/${local.account_id}/*"
      ]

      principals {
        type        = "Service"
        identifiers = ["logdelivery.elasticloadbalancing.amazonaws.com"]
      }

      condition {
        test     = "ArnLike"
        variable = "aws:SourceArn"
        values   = ["arn:${local.partition}:elasticloadbalancing:${local.region}:${local.account_id}:loadbalancer/*"]
      }
    }
  }

  # S3 server access logs of this account's buckets.
  dynamic "statement" {
    for_each = length(local.s3_prefixes) > 0 ? [1] : []

    content {
      sid       = "AllowS3ServerAccessLogs"
      effect    = "Allow"
      actions   = ["s3:PutObject"]
      resources = [for p in local.s3_prefixes : "${aws_s3_bucket.this.arn}/${p == "" ? "" : "${p}/"}*"]

      principals {
        type        = "Service"
        identifiers = ["logging.s3.amazonaws.com"]
      }

      condition {
        test     = "StringEquals"
        variable = "aws:SourceAccount"
        values   = [local.account_id]
      }
    }
  }
}

resource "aws_s3_bucket_policy" "this" {
  bucket = aws_s3_bucket.this.id
  policy = data.aws_iam_policy_document.this.json

  depends_on = [aws_s3_bucket_public_access_block.this]
}
