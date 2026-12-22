# Approved module: data-rds. A private, encrypted RDS instance (PostgreSQL, MySQL or MariaDB) with
# a password managed by RDS in Secrets Manager, TLS required, backups, monitoring and logs.
# See README.md.

locals {
  db = var.database

  major_minor = join(".", slice(split(".", local.db.engine_version), 0, min(2, length(split(".", local.db.engine_version)))))
  major       = split(".", local.db.engine_version)[0]

  # Parameter group family: postgres16, mysql8.0, mariadb10.11.
  family = local.db.engine == "postgres" ? "postgres${local.major}" : "${local.db.engine}${local.major_minor}"

  default_port = { postgres = 5432, mysql = 3306, mariadb = 3306 }[local.db.engine]

  # Logs RDS publishes to CloudWatch, per engine.
  log_exports = {
    postgres = ["postgresql", "upgrade"]
    mysql    = ["error", "general", "slowquery"]
    mariadb  = ["error", "general", "slowquery"]
  }[local.db.engine]

  # Engine settings that require TLS and log slow queries and schema changes.
  parameters = {
    postgres = {
      "rds.force_ssl"              = "1"
      "log_min_duration_statement" = "1000"
      "log_statement"              = "ddl"
    }
    mysql = {
      "require_secure_transport" = "1"
      "slow_query_log"           = "1"
      "long_query_time"          = "1"
    }
    mariadb = {
      "require_secure_transport" = "1"
      "slow_query_log"           = "1"
      "long_query_time"          = "1"
    }
  }[local.db.engine]

  db_tags = merge(var.tags, { Name = local.db.name, A2IResourceId = local.db.ir_resource_id })
}

# ---- Networking and settings ------------------------------------------------------------------

resource "aws_db_subnet_group" "this" {
  name        = local.db.name
  description = "Data subnets of ${local.db.name}"
  subnet_ids  = var.subnet_ids

  tags = local.db_tags
}

resource "aws_db_parameter_group" "this" {
  # The family is part of the name, so a major upgrade creates a new group before the old one goes.
  name        = "${local.db.name}-${replace(local.family, ".", "-")}"
  family      = local.family
  description = "Settings of ${local.db.name}: TLS required, slow queries logged"

  dynamic "parameter" {
    for_each = local.parameters

    content {
      name         = parameter.key
      value        = parameter.value
      apply_method = "pending-reboot"
    }
  }

  tags = local.db_tags

  lifecycle {
    create_before_destroy = true
  }
}

# RDS would create these log groups itself, unencrypted and kept forever; creating them first sets
# the key and retention.
resource "aws_cloudwatch_log_group" "this" {
  for_each = toset(local.log_exports)

  name              = "/aws/rds/instance/${local.db.name}/${each.value}"
  retention_in_days = var.logs.retention_days
  kms_key_id        = var.logs.kms_key_arn

  tags = local.db_tags
}

# ---- Database --------------------------------------------------------------------------------

resource "aws_db_instance" "this" {
  identifier     = local.db.name
  engine         = local.db.engine
  engine_version = local.db.engine_version
  instance_class = local.db.instance_class
  port           = coalesce(local.db.port, local.default_port)
  db_name        = local.db.database_name

  # Storage: gp3, encrypted with the workload key, optionally growing on its own.
  storage_type          = "gp3"
  allocated_storage     = local.db.allocated_storage_gb
  max_allocated_storage = local.db.max_allocated_storage_gb
  storage_encrypted     = true
  kms_key_id            = var.kms_key_arn

  # Network: private only, in the data subnets.
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = var.security_group_ids
  publicly_accessible    = false
  multi_az               = local.db.multi_az
  parameter_group_name   = aws_db_parameter_group.this.name
  ca_cert_identifier     = "rds-ca-rsa2048-g1"

  # Credentials: RDS generates the master password, keeps it in Secrets Manager (encrypted with
  # the workload key) and rotates it. Nobody types or stores it. IAM authentication is on too.
  username                            = local.db.master_username
  manage_master_user_password         = true
  master_user_secret_kms_key_id       = var.kms_key_arn
  iam_database_authentication_enabled = true

  # Backups and deletion.
  backup_retention_period   = local.db.backup_retention_days
  backup_window             = local.db.backup_window
  maintenance_window        = local.db.maintenance_window
  copy_tags_to_snapshot     = true
  delete_automated_backups  = false
  deletion_protection       = local.db.deletion_protection
  skip_final_snapshot       = false
  final_snapshot_identifier = "${local.db.name}-final"

  # Updates: minor versions in the maintenance window; major versions only when asked.
  auto_minor_version_upgrade  = true
  allow_major_version_upgrade = false

  # Monitoring and logs.
  monitoring_interval                   = local.db.monitoring_interval
  monitoring_role_arn                   = var.monitoring_role_arn
  performance_insights_enabled          = true
  performance_insights_kms_key_id       = var.kms_key_arn
  performance_insights_retention_period = 7
  enabled_cloudwatch_logs_exports       = local.log_exports

  tags = local.db_tags

  depends_on = [aws_cloudwatch_log_group.this]

  lifecycle {
    precondition {
      # DESIGN.md D11: production databases are Multi-AZ and protected from deletion.
      condition     = lookup(var.tags, "Environment", "") != "prod" || (local.db.multi_az && local.db.deletion_protection)
      error_message = "In prod, database.multi_az and database.deletion_protection must both be true."
    }
  }
}
