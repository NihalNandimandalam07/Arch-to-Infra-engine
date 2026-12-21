# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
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
}

# The app servers' role inferred for src/ir/examples/three_tier_web.json.
variables {
  role = {
    name             = "shop-dev-app-role"
    description      = "App servers of the shop dev workload"
    ir_resource_id   = "role_app"
    assumed_by       = "ec2"
    cloudwatch_agent = true
  }

  access = {
    s3_buckets = [{ bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "read_write" }]
    kms_keys   = [{ key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555", level = "read_write", via_services = ["s3"] }]
    log_groups = [{ log_group_arn = "arn:aws:logs:us-east-1:123456789012:log-group:/shop/dev/app" }]
  }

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

run "app_server_role" {
  command = plan

  assert {
    condition     = one(data.aws_iam_policy_document.trust.statement[0].principals).identifiers == toset(["ec2.amazonaws.com"])
    error_message = "Only EC2 may assume the role."
  }
  assert {
    condition     = length(aws_iam_instance_profile.this) == 1 && aws_iam_instance_profile.this[0].name == "shop-dev-app-role"
    error_message = "An EC2 role gets an instance profile of the same name."
  }
  assert {
    condition = toset([for a in aws_iam_role_policy_attachment.managed : a.policy_arn]) == toset([
      "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
      "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy",
    ])
    error_message = "Session Manager by default, plus the CloudWatch agent when asked."
  }
  assert {
    condition     = [for s in data.aws_iam_policy_document.access[0].statement : s.sid] == ["S3List0", "S3Read0", "S3Write0", "KmsUse0", "LogsWrite0"]
    error_message = "One statement per kind of access."
  }
  assert {
    condition = (
      data.aws_iam_policy_document.access[0].statement[1].resources == toset(["arn:aws:s3:::shop-dev-assets-123456789012-us-east-1/*"]) &&
      data.aws_iam_policy_document.access[0].statement[2].actions == toset(["s3:PutObject", "s3:AbortMultipartUpload", "s3:DeleteObject"])
    )
    error_message = "read_write reaches the bucket's objects, including deletes."
  }
  assert {
    condition = (
      one(data.aws_iam_policy_document.access[0].statement[3].condition).variable == "kms:ViaService" &&
      contains(one(data.aws_iam_policy_document.access[0].statement[3].condition).values, "s3.us-east-1.amazonaws.com") &&
      data.aws_iam_policy_document.access[0].statement[3].resources == toset(["arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"])
    )
    error_message = "The key is usable only through S3."
  }
  assert {
    condition     = data.aws_iam_policy_document.access[0].statement[4].resources == toset(["arn:aws:logs:us-east-1:123456789012:log-group:/shop/dev/app:*"])
    error_message = "Logs go only to the app's log group."
  }
  assert {
    condition     = alltrue([for s in data.aws_iam_policy_document.access[0].statement : !contains(s.resources, "*")])
    error_message = "No statement may use resource '*'."
  }
  assert {
    condition     = aws_iam_role.this.tags["Name"] == "shop-dev-app-role" && aws_iam_role.this.tags["A2IResourceId"] == "role_app" && aws_iam_role.this.permissions_boundary == null
    error_message = "Role tags and no boundary unless given."
  }
}

run "read_only_under_a_prefix" {
  command = plan

  variables {
    role = { name = "shop-dev-report-role", description = "Report job", ir_resource_id = "role_report", assumed_by = "ec2", ssm_access = false }
    access = {
      s3_buckets = [{ bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "read", prefix = "reports/" }]
    }
    permissions_boundary_arn = "arn:aws:iam::123456789012:policy/workload-boundary"
  }

  assert {
    condition     = [for s in data.aws_iam_policy_document.access[0].statement : s.sid] == ["S3List0", "S3Read0"]
    error_message = "read gives list and get, no write."
  }
  assert {
    condition = (
      contains(one(data.aws_iam_policy_document.access[0].statement[0].condition).values, "reports/*") &&
      data.aws_iam_policy_document.access[0].statement[1].resources == toset(["arn:aws:s3:::shop-dev-assets-123456789012-us-east-1/reports/*"])
    )
    error_message = "Listing and reading are limited to the prefix."
  }
  assert {
    condition     = length(aws_iam_role_policy_attachment.managed) == 0 && aws_iam_role.this.permissions_boundary == "arn:aws:iam::123456789012:policy/workload-boundary"
    error_message = "No managed policies when switched off; the boundary is set."
  }
}

run "rds_monitoring_role" {
  command = plan

  variables {
    role   = { name = "shop-dev-rds-monitoring-role", description = "RDS Enhanced Monitoring", ir_resource_id = "role_rds_monitoring", assumed_by = "rds_monitoring" }
    access = {}
  }

  assert {
    condition = (
      one(data.aws_iam_policy_document.trust.statement[0].principals).identifiers == toset(["monitoring.rds.amazonaws.com"]) &&
      one(data.aws_iam_policy_document.trust.statement[0].condition).variable == "aws:SourceAccount"
    )
    error_message = "RDS monitoring may assume it, for this account only."
  }
  assert {
    condition = (
      length(aws_iam_instance_profile.this) == 0 && length(aws_iam_role_policy.access) == 0 &&
      toset([for a in aws_iam_role_policy_attachment.managed : a.policy_arn]) == toset(["arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"])
    )
    error_message = "Only the managed monitoring policy; no instance profile or inline policy."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_name_outside_convention" {
  command = plan
  variables {
    role = { name = "ShopAppRole", description = "App", ir_resource_id = "role_app", assumed_by = "ec2" }
  }
  expect_failures = [var.role]
}

run "rejects_unknown_principal" {
  command = plan
  variables {
    role = { name = "shop-dev-app-role", description = "App", ir_resource_id = "role_app", assumed_by = "lambda" }
  }
  expect_failures = [var.role]
}

run "rejects_object_arn_as_bucket" {
  command = plan
  variables {
    access = { s3_buckets = [{ bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1/*", level = "read" }] }
  }
  expect_failures = [var.access]
}

run "rejects_wildcard_prefix" {
  command = plan
  variables {
    access = { s3_buckets = [{ bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "read", prefix = "*" }] }
  }
  expect_failures = [var.access]
}

run "rejects_admin_level" {
  command = plan
  variables {
    access = { s3_buckets = [{ bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "admin" }] }
  }
  expect_failures = [var.access]
}

run "rejects_key_without_via_service" {
  command = plan
  variables {
    access = { kms_keys = [{ key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555", level = "read", via_services = [] }] }
  }
  expect_failures = [var.access]
}

run "rejects_key_alias" {
  command = plan
  variables {
    access = { kms_keys = [{ key_arn = "arn:aws:kms:us-east-1:123456789012:alias/shop-dev-data", level = "read", via_services = ["s3"] }] }
  }
  expect_failures = [var.access]
}

run "rejects_wildcard_log_group" {
  command = plan
  variables {
    access = { log_groups = [{ log_group_arn = "arn:aws:logs:us-east-1:123456789012:log-group:*" }] }
  }
  expect_failures = [var.access]
}

run "rejects_duplicate_bucket" {
  command = plan
  variables {
    access = {
      s3_buckets = [
        { bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "read" },
        { bucket_arn = "arn:aws:s3:::shop-dev-assets-123456789012-us-east-1", level = "write" },
      ]
    }
  }
  expect_failures = [var.access]
}

run "rejects_access_on_monitoring_role" {
  command = plan
  variables {
    role = { name = "shop-dev-rds-monitoring-role", description = "RDS Enhanced Monitoring", ir_resource_id = "role_rds_monitoring", assumed_by = "rds_monitoring" }
  }
  expect_failures = [aws_iam_role.this]
}

run "rejects_reserved_tags" {
  command = plan
  variables {
    tags = {
      Application   = "shop"
      Environment   = "dev"
      Owner         = "platform-team"
      CostCenter    = "1234"
      ManagedBy     = "terraform"
      GeneratedBy   = "arch-to-infra-engine"
      A2IJobId      = "job123"
      A2IResourceId = "x"
    }
  }
  expect_failures = [var.tags]
}
