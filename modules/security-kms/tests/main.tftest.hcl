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

# The keys inferred for src/ir/examples/three_tier_web.json, as the Assembly tool would pass them.
variables {
  keys = {
    kms_data = {
      alias          = "alias/shop-dev-data"
      description    = "Encrypts the shop dev database, buckets and app server volumes"
      ir_resource_id = "kms_data"
      service_access = ["autoscaling"]
    }
    kms_logs = {
      alias          = "alias/shop-dev-logs"
      description    = "Encrypts the shop dev log groups, including VPC flow logs"
      ir_resource_id = "kms_logs"
      service_access = ["cloudwatch_logs"]
    }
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

run "three_tier_keys" {
  command = plan

  assert {
    condition     = length(aws_kms_key.this) == 2 && length(aws_kms_alias.this) == 2
    error_message = "Two keys, each with an alias."
  }
  assert {
    condition = alltrue([
      for k in aws_kms_key.this :
      k.enable_key_rotation && k.rotation_period_in_days == 365 && k.deletion_window_in_days == 30 &&
      k.customer_master_key_spec == "SYMMETRIC_DEFAULT" && k.multi_region == false && k.bypass_policy_lockout_safety_check == false
    ])
    error_message = "Symmetric single-Region keys, rotated yearly, 30-day deletion window, lockout check kept."
  }
  assert {
    condition     = aws_kms_alias.this["kms_data"].name == "alias/shop-dev-data"
    error_message = "Alias from the input."
  }
  assert {
    condition = (
      aws_kms_key.this["kms_logs"].tags["Name"] == "alias/shop-dev-logs" &&
      aws_kms_key.this["kms_logs"].tags["A2IResourceId"] == "kms_logs" &&
      aws_kms_key.this["kms_logs"].tags["CostCenter"] == "1234"
    )
    error_message = "Keys carry the mandatory tags plus their own Name and A2IResourceId."
  }
  assert {
    condition     = [for s in data.aws_iam_policy_document.key["kms_logs"].statement : s.sid] == ["EnableIAMPolicies", "AllowCloudWatchLogs"]
    error_message = "The logs key lets IAM manage it and CloudWatch Logs use it, nothing else."
  }
  assert {
    condition = (
      one(data.aws_iam_policy_document.key["kms_logs"].statement[1].condition).variable == "kms:EncryptionContext:aws:logs:arn" &&
      length(one(data.aws_iam_policy_document.key["kms_logs"].statement[1].condition).values) == 2 &&
      contains(one(data.aws_iam_policy_document.key["kms_logs"].statement[1].condition).values, "arn:aws:logs:us-east-1:123456789012:log-group:/shop/dev/*") &&
      contains(one(data.aws_iam_policy_document.key["kms_logs"].statement[1].condition).values, "arn:aws:logs:us-east-1:123456789012:log-group:/aws/rds/instance/shop-dev-*")
    )
    error_message = "CloudWatch Logs may use the key only for this workload's log groups."
  }
  assert {
    condition     = [for s in data.aws_iam_policy_document.key["kms_data"].statement : s.sid] == ["EnableIAMPolicies", "AllowAutoScalingUse", "AllowAutoScalingGrantsForVolumes"]
    error_message = "The data key lets IAM manage it and Auto Scaling use it for volumes."
  }
  assert {
    condition = (
      one(data.aws_iam_policy_document.key["kms_data"].statement[1].principals).identifiers == toset(["arn:aws:iam::123456789012:role/aws-service-role/autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling"]) &&
      data.aws_iam_policy_document.key["kms_data"].statement[2].actions == toset(["kms:CreateGrant"]) &&
      one(data.aws_iam_policy_document.key["kms_data"].statement[2].condition).variable == "kms:GrantIsForAWSResource"
    )
    error_message = "Auto Scaling access is limited to its service-linked role, and grants to AWS resources."
  }
}

run "key_without_service_access" {
  command = plan

  variables {
    keys = {
      kms_secrets = { alias = "alias/shop-dev-secrets", description = "Encrypts the shop dev secrets", ir_resource_id = "kms_secrets", rotation_period_in_days = 90, deletion_window_in_days = 7 }
    }
  }

  assert {
    condition     = [for s in data.aws_iam_policy_document.key["kms_secrets"].statement : s.sid] == ["EnableIAMPolicies"]
    error_message = "Without service_access the policy only delegates to IAM."
  }
  assert {
    condition     = aws_kms_key.this["kms_secrets"].rotation_period_in_days == 90 && aws_kms_key.this["kms_secrets"].deletion_window_in_days == 7
    error_message = "Rotation and deletion window from the input."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_alias_outside_convention" {
  command = plan
  variables {
    keys = { kms_data = { alias = "shop-dev-data", description = "Data", ir_resource_id = "kms_data" } }
  }
  expect_failures = [var.keys]
}

run "rejects_reserved_aws_alias" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/aws-dev-data", description = "Data", ir_resource_id = "kms_data" } }
  }
  expect_failures = [var.keys]
}

run "rejects_unknown_service" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_data", service_access = ["everyone"] } }
  }
  expect_failures = [var.keys]
}

run "rejects_short_rotation_period" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_data", rotation_period_in_days = 30 } }
  }
  expect_failures = [var.keys]
}

run "rejects_long_deletion_window" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_data", deletion_window_in_days = 31 } }
  }
  expect_failures = [var.keys]
}

run "rejects_empty_description" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/shop-dev-data", description = " ", ir_resource_id = "kms_data" } }
  }
  expect_failures = [var.keys]
}

run "rejects_mismatched_ir_id" {
  command = plan
  variables {
    keys = { kms_data = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_other" } }
  }
  expect_failures = [var.keys]
}

run "rejects_duplicate_alias" {
  command = plan
  variables {
    keys = {
      kms_data  = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_data" }
      kms_data2 = { alias = "alias/shop-dev-data", description = "Data", ir_resource_id = "kms_data2" }
    }
  }
  expect_failures = [var.keys]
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
      Name        = "override"
    }
  }
  expect_failures = [var.tags]
}
