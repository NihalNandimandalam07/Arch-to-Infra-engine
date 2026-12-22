# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {}

# rds_main of src/ir/examples/three_tier_web.json, as the Assembly tool would pass it.
variables {
  database = {
    name                     = "shop-dev-main-rds"
    ir_resource_id           = "rds_main"
    engine                   = "postgres"
    engine_version           = "16"
    instance_class           = "db.t4g.medium"
    max_allocated_storage_gb = 100
    multi_az                 = true
    database_name            = "shop"
  }

  subnet_ids          = ["subnet-0a1b2c3d4e5f60005", "subnet-0a1b2c3d4e5f60006"]
  security_group_ids  = ["sg-0a1b2c3d4e5f60003"]
  kms_key_arn         = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  monitoring_role_arn = "arn:aws:iam::123456789012:role/shop-dev-rds-monitoring-role"
  logs                = { kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/66666666-7777-8888-9999-000000000000" }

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

run "postgres_database" {
  command = plan

  assert {
    condition = (
      aws_db_instance.this.publicly_accessible == false &&
      aws_db_instance.this.storage_encrypted &&
      aws_db_instance.this.kms_key_id == var.kms_key_arn &&
      aws_db_instance.this.storage_type == "gp3"
    )
    error_message = "Private, encrypted with the given key, on gp3."
  }
  assert {
    condition = (
      aws_db_instance.this.manage_master_user_password &&
      aws_db_instance.this.master_user_secret_kms_key_id == var.kms_key_arn &&
      aws_db_instance.this.password == null &&
      aws_db_instance.this.iam_database_authentication_enabled
    )
    error_message = "RDS manages the password in Secrets Manager; IAM authentication is on."
  }
  assert {
    condition = (
      aws_db_instance.this.backup_retention_period == 7 &&
      aws_db_instance.this.deletion_protection &&
      aws_db_instance.this.skip_final_snapshot == false &&
      aws_db_instance.this.final_snapshot_identifier == "shop-dev-main-rds-final" &&
      aws_db_instance.this.copy_tags_to_snapshot &&
      aws_db_instance.this.delete_automated_backups == false
    )
    error_message = "Backups kept 7 days, deletion protection, a final snapshot."
  }
  assert {
    condition = (
      aws_db_instance.this.monitoring_interval == 60 &&
      aws_db_instance.this.performance_insights_enabled &&
      aws_db_instance.this.performance_insights_kms_key_id == var.kms_key_arn &&
      aws_db_instance.this.enabled_cloudwatch_logs_exports == toset(["postgresql", "upgrade"])
    )
    error_message = "Enhanced Monitoring, Performance Insights and log exports are on."
  }
  assert {
    condition = (
      aws_db_instance.this.port == 5432 && aws_db_instance.this.multi_az &&
      aws_db_instance.this.auto_minor_version_upgrade && aws_db_instance.this.allow_major_version_upgrade == false &&
      aws_db_instance.this.max_allocated_storage == 100
    )
    error_message = "Default port, Multi-AZ, minor upgrades only, storage may grow to 100 GB."
  }
  assert {
    condition = (
      aws_db_parameter_group.this.family == "postgres16" &&
      aws_db_parameter_group.this.name == "shop-dev-main-rds-postgres16" &&
      contains([for p in aws_db_parameter_group.this.parameter : "${p.name}=${p.value}"], "rds.force_ssl=1")
    )
    error_message = "A postgres16 parameter group that requires TLS."
  }
  assert {
    condition = (
      toset(keys(aws_cloudwatch_log_group.this)) == toset(["postgresql", "upgrade"]) &&
      aws_cloudwatch_log_group.this["postgresql"].name == "/aws/rds/instance/shop-dev-main-rds/postgresql" &&
      aws_cloudwatch_log_group.this["postgresql"].retention_in_days == 365 &&
      aws_cloudwatch_log_group.this["postgresql"].kms_key_id == var.logs.kms_key_arn
    )
    error_message = "Encrypted log groups with retention, created before RDS would make its own."
  }
  assert {
    condition     = aws_db_instance.this.tags["Name"] == "shop-dev-main-rds" && aws_db_instance.this.tags["A2IResourceId"] == "rds_main"
    error_message = "Database tags."
  }
}

run "mysql_database" {
  command = plan

  variables {
    database = {
      name           = "shop-dev-orders-rds"
      ir_resource_id = "rds_orders"
      engine         = "mysql"
      engine_version = "8.0.39"
      instance_class = "db.t4g.small"
    }
  }

  assert {
    condition = (
      aws_db_parameter_group.this.family == "mysql8.0" &&
      contains([for p in aws_db_parameter_group.this.parameter : "${p.name}=${p.value}"], "require_secure_transport=1") &&
      aws_db_instance.this.port == 3306 &&
      aws_db_instance.this.multi_az == false &&
      aws_db_instance.this.enabled_cloudwatch_logs_exports == toset(["error", "general", "slowquery"])
    )
    error_message = "MySQL 8.0 with TLS required, default port, single-AZ in dev."
  }
}

run "prod_database" {
  command = plan

  variables {
    tags = {
      Application = "shop"
      Environment = "prod"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
    }
  }

  assert {
    condition     = aws_db_instance.this.multi_az && aws_db_instance.this.deletion_protection
    error_message = "Prod is Multi-AZ with deletion protection."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_single_az_in_prod" {
  command = plan
  variables {
    database = { name = "shop-prod-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium", multi_az = false }
    tags = {
      Application = "shop"
      Environment = "prod"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
    }
  }
  expect_failures = [aws_db_instance.this]
}

run "rejects_name_outside_convention" {
  command = plan
  variables {
    database = { name = "1shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium" }
  }
  expect_failures = [var.database]
}

run "rejects_unknown_engine" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "unknown", engine_version = "16", instance_class = "db.t4g.medium" }
  }
  expect_failures = [var.database]
}

run "rejects_unsupported_version" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "11", instance_class = "db.t4g.medium" }
  }
  expect_failures = [var.database]
}

run "rejects_reserved_master_username" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium", master_username = "postgres" }
  }
  expect_failures = [var.database]
}

run "rejects_backups_off" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium", backup_retention_days = 0 }
  }
  expect_failures = [var.database]
}

run "rejects_monitoring_off" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium", monitoring_interval = 0 }
  }
  expect_failures = [var.database]
}

run "rejects_storage_that_cant_grow" {
  command = plan
  variables {
    database = { name = "shop-dev-main-rds", ir_resource_id = "rds_main", engine = "postgres", engine_version = "16", instance_class = "db.t4g.medium", allocated_storage_gb = 100, max_allocated_storage_gb = 50 }
  }
  expect_failures = [var.database]
}

run "rejects_single_subnet" {
  command = plan
  variables {
    subnet_ids = ["subnet-0a1b2c3d4e5f60005"]
  }
  expect_failures = [var.subnet_ids]
}

run "rejects_short_log_retention" {
  command = plan
  variables {
    logs = { kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/66666666-7777-8888-9999-000000000000", retention_days = 30 }
  }
  expect_failures = [var.logs]
}

run "rejects_key_alias" {
  command = plan
  variables {
    kms_key_arn = "alias/shop-dev-data"
  }
  expect_failures = [var.kms_key_arn]
}
