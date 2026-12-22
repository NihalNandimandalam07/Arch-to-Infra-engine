# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml and wires IDs from other modules' outputs (network-vpc data subnets,
# security-sg, security-kms, the security-iam-role monitoring role). One database per call.
#
# Checks that involve more than one variable are preconditions on aws_db_instance.this (main.tf).

variable "database" {
  description = <<-EOT
    The RDS instance. name ends in '-rds' (at most 63 characters). engine is postgres, mysql or
    mariadb; engine_version is a major version (16, 8.0, 10.11) or a full one (16.4). In prod,
    multi_az and deletion_protection must be on.
  EOT
  type = object({
    name                     = string
    ir_resource_id           = string
    engine                   = string
    engine_version           = string
    instance_class           = string
    allocated_storage_gb     = optional(number, 20)
    max_allocated_storage_gb = optional(number)
    multi_az                 = optional(bool, false)
    database_name            = optional(string)
    master_username          = optional(string, "dbadmin")
    port                     = optional(number)
    backup_retention_days    = optional(number, 7)
    backup_window            = optional(string)
    maintenance_window       = optional(string)
    deletion_protection      = optional(bool, true)
    monitoring_interval      = optional(number, 60)
  })

  validation {
    # RDS identifiers start with a letter and have no double or trailing hyphens.
    condition     = can(regex("^[a-z][a-z0-9]*(-[a-z0-9]+)*-rds$", var.database.name)) && length(var.database.name) <= 63
    error_message = "database.name must start with a letter, be lowercase words joined by hyphens, end in '-rds' and be at most 63 characters (config/naming.yaml)."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.database.ir_resource_id))
    error_message = "database.ir_resource_id must be an IR resource id."
  }
  validation {
    condition     = contains(["postgres", "mysql", "mariadb"], var.database.engine)
    error_message = "database.engine must be postgres, mysql or mariadb (an 'unknown' engine must be resolved in review)."
  }
  validation {
    # Supported major versions; a full version (16.4) is accepted too.
    condition = can(regex(lookup({
      postgres = "^1[3-7](\\.[0-9]+)?$"
      mysql    = "^8\\.(0|4)(\\.[0-9]+)?$"
      mariadb  = "^(10\\.(6|11)|11\\.4)(\\.[0-9]+)?$"
    }, var.database.engine, "^$"), var.database.engine_version))
    error_message = "database.engine_version must be a supported version: postgres 13 to 17, mysql 8.0 or 8.4, mariadb 10.6, 10.11 or 11.4 (optionally with a minor version, e.g. 16.4)."
  }
  validation {
    condition     = can(regex("^db\\.[a-z0-9]+\\.[a-z0-9]+$", var.database.instance_class))
    error_message = "database.instance_class must be an RDS instance class such as db.t4g.medium."
  }
  validation {
    condition = (
      var.database.allocated_storage_gb >= 20 && var.database.allocated_storage_gb <= 65536 &&
      floor(var.database.allocated_storage_gb) == var.database.allocated_storage_gb &&
      (var.database.max_allocated_storage_gb == null || try(var.database.max_allocated_storage_gb > var.database.allocated_storage_gb && var.database.max_allocated_storage_gb <= 65536, false))
    )
    error_message = "database.allocated_storage_gb must be 20 to 65536 GB, and max_allocated_storage_gb (storage autoscaling) larger than it."
  }
  validation {
    condition     = var.database.database_name == null || can(regex("^[a-zA-Z][a-zA-Z0-9_]{0,62}$", coalesce(var.database.database_name, "-")))
    error_message = "database.database_name must start with a letter and contain only letters, digits and underscores (at most 63)."
  }
  validation {
    condition = (
      can(regex("^[a-zA-Z][a-zA-Z0-9_]{0,15}$", var.database.master_username)) &&
      !contains(["admin", "root", "postgres", "mysql", "rdsadmin", "rdsrepladmin", "rds_superuser", "rdsproxyadmin"], lower(var.database.master_username))
    )
    error_message = "database.master_username must be 1 to 16 letters, digits or underscores, start with a letter, and not be a reserved or well-known name (admin, root, postgres, ...)."
  }
  validation {
    condition     = var.database.port == null || try(var.database.port >= 1150 && var.database.port <= 65535, false)
    error_message = "database.port must be 1150 to 65535 (an RDS rule), or null for the engine's default."
  }
  validation {
    # 0 would switch automated backups off.
    condition     = var.database.backup_retention_days >= 1 && var.database.backup_retention_days <= 35 && floor(var.database.backup_retention_days) == var.database.backup_retention_days
    error_message = "database.backup_retention_days must be 1 to 35: automated backups can't be switched off."
  }
  validation {
    condition = (
      (var.database.backup_window == null || can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]$", coalesce(var.database.backup_window, "-")))) &&
      (var.database.maintenance_window == null || can(regex("^(mon|tue|wed|thu|fri|sat|sun):([01][0-9]|2[0-3]):[0-5][0-9]-(mon|tue|wed|thu|fri|sat|sun):([01][0-9]|2[0-3]):[0-5][0-9]$", coalesce(var.database.maintenance_window, "-"))))
    )
    error_message = "backup_window must look like 03:00-04:00 and maintenance_window like sun:05:00-sun:06:00 (UTC)."
  }
  validation {
    condition     = contains([1, 5, 10, 15, 30, 60], var.database.monitoring_interval)
    error_message = "database.monitoring_interval must be 1, 5, 10, 15, 30 or 60 seconds (Enhanced Monitoring is always on)."
  }
}

variable "subnet_ids" {
  description = "Private data-tier subnets in at least two Availability Zones (network-vpc subnet_ids_by_tier[\"private_data\"])."
  type        = list(string)

  validation {
    condition     = length(distinct(var.subnet_ids)) >= 2 && alltrue([for s in var.subnet_ids : can(regex("^subnet-[0-9a-f]{8,17}$", s))])
    error_message = "subnet_ids must be at least two subnet IDs (RDS needs two Availability Zones)."
  }
}

variable "security_group_ids" {
  description = "Security groups of the database (security-sg output), typically one that accepts the engine port from the app group only."
  type        = list(string)

  validation {
    condition     = length(var.security_group_ids) >= 1 && length(var.security_group_ids) <= 5 && alltrue([for s in var.security_group_ids : can(regex("^sg-[0-9a-f]{8,17}$", s))])
    error_message = "security_group_ids must be one to five security group IDs."
  }
}

variable "kms_key_arn" {
  description = "Customer-managed KMS key for the storage, snapshots, Performance Insights and the master password secret (security-kms output)."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.kms_key_arn))
    error_message = "kms_key_arn must be a KMS key ARN (not an alias)."
  }
}

variable "monitoring_role_arn" {
  description = "Role RDS Enhanced Monitoring uses to publish OS metrics (security-iam-role with assumed_by = rds_monitoring)."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:role/.+$", var.monitoring_role_arn))
    error_message = "monitoring_role_arn must be an IAM role ARN."
  }
}

variable "logs" {
  description = <<-EOT
    The database's CloudWatch log groups (/aws/rds/instance/<name>/<log>, a name RDS fixes).
    kms_key_arn is a key whose policy lets CloudWatch Logs use it for these groups (security-kms
    with cloudwatch_logs).
  EOT
  type = object({
    kms_key_arn    = string
    retention_days = optional(number, 365)
  })

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.logs.kms_key_arn))
    error_message = "logs.kms_key_arn must be a KMS key ARN (not an alias)."
  }
  validation {
    condition     = contains([90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.logs.retention_days)
    error_message = "logs.retention_days must be a CloudWatch retention value of at least 90 days."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId. Environment = prod requires multi_az and deletion
    protection.
  EOT
  type        = map(string)

  validation {
    condition = alltrue([
      for k in ["Application", "Environment", "Owner", "CostCenter", "ManagedBy", "GeneratedBy", "A2IJobId"] :
      trimspace(lookup(var.tags, k, "")) != ""
    ])
    error_message = "tags must include Application, Environment, Owner, CostCenter, ManagedBy, GeneratedBy and A2IJobId."
  }
  validation {
    condition     = !contains(keys(var.tags), "Name") && !contains(keys(var.tags), "A2IResourceId")
    error_message = "tags may not include Name or A2IResourceId; the module sets them per resource."
  }
  validation {
    condition     = lookup(var.tags, "ManagedBy", "") == "terraform" && lookup(var.tags, "GeneratedBy", "") == "arch-to-infra-engine"
    error_message = "tags ManagedBy must be 'terraform' and GeneratedBy must be 'arch-to-infra-engine'."
  }
}
