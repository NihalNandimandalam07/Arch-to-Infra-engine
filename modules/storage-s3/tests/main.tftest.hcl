# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
  # Give mocked values during plan too, so the bucket ARN in the policy is known.
  override_during = plan

  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1" }
  }
}

# The assets bucket of src/ir/examples/three_tier_web.json.
variables {
  bucket = {
    name           = "shop-dev-assets-123456789012-us-east-1"
    ir_resource_id = "s3_assets"
    purpose        = "static_assets"
  }

  kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"

  access_logging = { target_bucket = "shop-dev-logs-123456789012-us-east-1", target_prefix = "s3/assets/" }

  tags = {
    Application = "shop"
    Environment = "dev"
    Owner       = "platform-team"
    CostCenter  = "1234"
    ManagedBy   = "terraform"
    GeneratedBy = "arch-to-infra-engine"
    A2IJobId    = "job123"
  }
}

# ---- what gets built -----------------------------------------------------------------------

run "assets_bucket" {
  command = plan

  assert {
    condition     = aws_s3_bucket.this.bucket == "shop-dev-assets-123456789012-us-east-1" && aws_s3_bucket.this.force_destroy == false
    error_message = "The bucket, never force-destroyed."
  }
  assert {
    condition = (
      aws_s3_bucket_public_access_block.this.block_public_acls && aws_s3_bucket_public_access_block.this.block_public_policy &&
      aws_s3_bucket_public_access_block.this.ignore_public_acls && aws_s3_bucket_public_access_block.this.restrict_public_buckets
    )
    error_message = "All public access is blocked."
  }
  assert {
    condition     = one(aws_s3_bucket_ownership_controls.this.rule).object_ownership == "BucketOwnerEnforced"
    error_message = "ACLs are off."
  }
  assert {
    condition     = one(aws_s3_bucket_versioning.this.versioning_configuration).status == "Enabled"
    error_message = "Versioning is on."
  }
  assert {
    condition = (
      one(one(aws_s3_bucket_server_side_encryption_configuration.this.rule).apply_server_side_encryption_by_default).sse_algorithm == "aws:kms" &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.this.rule).apply_server_side_encryption_by_default).kms_master_key_id == var.kms_key_arn &&
      one(aws_s3_bucket_server_side_encryption_configuration.this.rule).bucket_key_enabled
    )
    error_message = "Default encryption with the given key and S3 Bucket Keys."
  }
  assert {
    condition     = [for s in data.aws_iam_policy_document.this.statement : s.sid] == ["DenyInsecureTransport", "DenyOutdatedTls", "DenyNonKmsEncryption", "DenyOtherKmsKeys"]
    error_message = "TLS-only policy that also refuses other encryption; no log delivery."
  }
  assert {
    condition     = [for r in aws_s3_bucket_lifecycle_configuration.this.rule : r.id] == ["retention", "custodian-multipart-abort"]
    error_message = "Retention rule plus the organisation's Custodian rule."
  }
  assert {
    condition = (
      one(aws_s3_bucket_lifecycle_configuration.this.rule[0].noncurrent_version_expiration).noncurrent_days == 90 &&
      length(aws_s3_bucket_lifecycle_configuration.this.rule[0].expiration) == 0
    )
    error_message = "Old versions expire after 90 days; current objects are kept."
  }
  assert {
    condition     = length(aws_s3_bucket_logging.this) == 1 && aws_s3_bucket_logging.this[0].target_prefix == "s3/assets/"
    error_message = "Access logs go to the log bucket."
  }
  assert {
    condition     = aws_s3_bucket.this.tags["Name"] == "shop-dev-assets-123456789012-us-east-1" && aws_s3_bucket.this.tags["A2IResourceId"] == "s3_assets"
    error_message = "Bucket tags."
  }
}

run "log_bucket" {
  command = plan

  override_resource {
    target          = aws_s3_bucket.this
    values          = { arn = "arn:aws:s3:::shop-dev-logs-123456789012-us-east-1" }
    override_during = plan
  }

  variables {
    bucket         = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs" }
    kms_key_arn    = null
    access_logging = null
    log_delivery   = { alb_prefixes = ["alb/web"], s3_access_log_prefixes = ["s3"] }
    retention      = { current_version_expiration_days = 365, noncurrent_version_expiration_days = 30 }
  }

  assert {
    condition = (
      one(one(aws_s3_bucket_server_side_encryption_configuration.this.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256" &&
      one(aws_s3_bucket_server_side_encryption_configuration.this.rule).bucket_key_enabled == false
    )
    error_message = "A log bucket uses SSE-S3, as AWS log delivery requires."
  }
  assert {
    condition     = [for s in data.aws_iam_policy_document.this.statement : s.sid] == ["DenyInsecureTransport", "DenyOutdatedTls", "AllowAlbLogDelivery", "AllowS3ServerAccessLogs"]
    error_message = "TLS-only policy plus the two log deliveries."
  }
  assert {
    condition = (
      one(data.aws_iam_policy_document.this.statement[2].principals).identifiers == toset(["logdelivery.elasticloadbalancing.amazonaws.com"]) &&
      data.aws_iam_policy_document.this.statement[2].resources == toset(["arn:aws:s3:::shop-dev-logs-123456789012-us-east-1/alb/web/AWSLogs/123456789012/*"]) &&
      contains(one(data.aws_iam_policy_document.this.statement[2].condition).values, "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/*")
    )
    error_message = "Load balancer logs: the delivery service, under the prefix and this account, from this account's load balancers."
  }
  assert {
    condition = (
      one(data.aws_iam_policy_document.this.statement[3].principals).identifiers == toset(["logging.s3.amazonaws.com"]) &&
      data.aws_iam_policy_document.this.statement[3].resources == toset(["arn:aws:s3:::shop-dev-logs-123456789012-us-east-1/s3/*"]) &&
      one(data.aws_iam_policy_document.this.statement[3].condition).variable == "aws:SourceAccount"
    )
    error_message = "S3 server access logs: the logging service, under the prefix, from this account."
  }
  assert {
    condition     = one(aws_s3_bucket_lifecycle_configuration.this.rule[0].expiration).days == 365 && length(aws_s3_bucket_logging.this) == 0
    error_message = "Logs are deleted after a year; the log bucket doesn't log itself."
  }
}

run "log_bucket_without_prefix_and_versioning" {
  command = plan

  override_resource {
    target          = aws_s3_bucket.this
    values          = { arn = "arn:aws:s3:::shop-dev-logs-123456789012-us-east-1" }
    override_during = plan
  }

  variables {
    bucket         = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs", versioning = false }
    kms_key_arn    = null
    access_logging = null
    log_delivery   = { alb_prefixes = [""] }
  }

  assert {
    condition     = data.aws_iam_policy_document.this.statement[2].resources == toset(["arn:aws:s3:::shop-dev-logs-123456789012-us-east-1/AWSLogs/123456789012/*"])
    error_message = "Without a prefix, logs go straight under AWSLogs/."
  }
  assert {
    condition     = one(aws_s3_bucket_versioning.this.versioning_configuration).status == "Suspended"
    error_message = "A log bucket may switch versioning off."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_name_outside_convention" {
  command = plan
  variables {
    bucket = { name = "shop-assets", ir_resource_id = "s3_assets", purpose = "static_assets" }
  }
  expect_failures = [var.bucket]
}

run "rejects_name_from_another_account" {
  command = plan
  variables {
    bucket = { name = "shop-dev-assets-999999999999-us-east-1", ir_resource_id = "s3_assets", purpose = "static_assets" }
  }
  expect_failures = [aws_s3_bucket.this]
}

run "rejects_bucket_without_key" {
  command = plan
  variables {
    kms_key_arn = null
  }
  expect_failures = [aws_s3_bucket.this]
}

run "rejects_key_on_log_bucket" {
  command = plan
  variables {
    bucket         = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs" }
    access_logging = null
    log_delivery   = { alb_prefixes = ["alb/web"] }
  }
  expect_failures = [aws_s3_bucket.this]
}

run "rejects_log_delivery_on_data_bucket" {
  command = plan
  variables {
    kms_key_arn    = null
    access_logging = null
    log_delivery   = { alb_prefixes = ["alb/web"] }
  }
  expect_failures = [aws_s3_bucket.this]
}

run "rejects_log_bucket_logging_itself" {
  command = plan
  variables {
    bucket       = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs" }
    kms_key_arn  = null
    log_delivery = { s3_access_log_prefixes = ["s3"] }
  }
  expect_failures = [aws_s3_bucket.this]
}

run "rejects_versioning_off_for_data" {
  command = plan
  variables {
    bucket = { name = "shop-dev-assets-123456789012-us-east-1", ir_resource_id = "s3_assets", purpose = "static_assets", versioning = false }
  }
  expect_failures = [var.bucket]
}

run "rejects_awslogs_in_prefix" {
  command = plan
  variables {
    bucket         = { name = "shop-dev-logs-123456789012-us-east-1", ir_resource_id = "s3_logs", purpose = "logs" }
    kms_key_arn    = null
    access_logging = null
    log_delivery   = { alb_prefixes = ["/AWSLogs/"] }
  }
  expect_failures = [var.log_delivery]
}

run "rejects_early_standard_ia" {
  command = plan
  variables {
    retention = { transition_to_standard_ia_days = 7 }
  }
  expect_failures = [var.retention]
}

run "rejects_expiry_before_transition" {
  command = plan
  variables {
    retention = { transition_to_standard_ia_days = 60, current_version_expiration_days = 30 }
  }
  expect_failures = [var.retention]
}

run "rejects_key_alias" {
  command = plan
  variables {
    kms_key_arn = "alias/shop-dev-data"
  }
  expect_failures = [var.kms_key_arn]
}

run "rejects_reserved_tags" {
  command = plan
  variables {
    tags = {
      Application = "shop"
      Environment = "dev"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
      Name        = "x"
    }
  }
  expect_failures = [var.tags]
}
