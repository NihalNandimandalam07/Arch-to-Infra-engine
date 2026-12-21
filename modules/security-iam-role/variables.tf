# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml. The IR describes a role's access as intents (DESIGN.md §7.2: "read" or
# "write" on a target); the Security & IAM tool turns each target into its ARN and passes it here,
# and this module turns the intents into least-privilege policy statements. One role per call.
#
# Checks that involve more than one variable are preconditions on aws_iam_role.this (main.tf).

variable "role" {
  description = <<-EOT
    The role. name ends in '-role' (at most 64 characters). assumed_by is who may take on the role:
      ec2             EC2 instances (an instance profile of the same name is created)
      rds_monitoring  RDS Enhanced Monitoring (gets the AWS managed monitoring policy; no access)
    ssm_access attaches AmazonSSMManagedInstanceCore to an ec2 role, so instances can be reached
    with Session Manager instead of SSH. cloudwatch_agent attaches CloudWatchAgentServerPolicy.
  EOT
  type = object({
    name                 = string
    description          = string
    ir_resource_id       = string
    assumed_by           = string
    ssm_access           = optional(bool, true)
    cloudwatch_agent     = optional(bool, false)
    max_session_duration = optional(number, 3600)
  })

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-role$", var.role.name)) && length(var.role.name) <= 64
    error_message = "role.name must be lowercase words joined by hyphens, ending in '-role', at most 64 characters (config/naming.yaml)."
  }
  validation {
    # The characters IAM accepts in a role description.
    condition     = can(regex("^[\\p{L}\\p{M}\\p{Z}\\p{S}\\p{N}\\p{P}]{1,1000}$", var.role.description)) && length(trimspace(var.role.description)) > 0
    error_message = "role.description must be 1 to 1000 printable characters."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.role.ir_resource_id))
    error_message = "role.ir_resource_id must be an IR resource id."
  }
  validation {
    condition     = contains(["ec2", "rds_monitoring"], var.role.assumed_by)
    error_message = "role.assumed_by must be ec2 or rds_monitoring (VPC flow log roles come with network-vpc)."
  }
  validation {
    condition     = var.role.max_session_duration >= 3600 && var.role.max_session_duration <= 43200 && floor(var.role.max_session_duration) == var.role.max_session_duration
    error_message = "role.max_session_duration must be 3600 to 43200 seconds."
  }
}

variable "access" {
  description = <<-EOT
    What the role may reach, from the IR's access intents. level is read, write or read_write.
      s3_buckets   {bucket_arn, level, prefix}: objects in the bucket, or only under prefix
      kms_keys     {key_arn, level, via_services}: use of the key only through the listed
                   services (s3, rds, ec2, logs, secretsmanager, sns, sqs)
      log_groups   {log_group_arn}: write log streams and events to the group
    read_write on a bucket also allows deleting objects.
  EOT
  type = object({
    s3_buckets = optional(list(object({
      bucket_arn = string
      level      = string
      prefix     = optional(string)
    })), [])
    kms_keys = optional(list(object({
      key_arn      = string
      level        = string
      via_services = list(string)
    })), [])
    log_groups = optional(list(object({
      log_group_arn = string
    })), [])
  })
  default = {}

  validation {
    condition = alltrue([
      for b in var.access.s3_buckets :
      can(regex("^arn:aws[a-z-]*:s3:::[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", b.bucket_arn)) && contains(["read", "write", "read_write"], b.level)
    ])
    error_message = "Every s3_buckets entry needs a bucket ARN (not an object ARN) and a level of read, write or read_write."
  }
  validation {
    # A prefix is a folder-like path without wildcards: the module adds the "*".
    condition = alltrue([
      for b in var.access.s3_buckets :
      b.prefix == null || can(regex("^[A-Za-z0-9!_.'()-]+(/[A-Za-z0-9!_.'()-]+)*/?$", coalesce(b.prefix, "-")))
    ])
    error_message = "An s3_buckets prefix must be a path such as uploads/ (no leading slash, no wildcards)."
  }
  validation {
    condition = alltrue([
      for k in var.access.kms_keys :
      can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", k.key_arn)) && contains(["read", "write", "read_write"], k.level)
    ])
    error_message = "Every kms_keys entry needs a KMS key ARN (not an alias) and a level of read, write or read_write."
  }
  validation {
    condition = alltrue([
      for k in var.access.kms_keys :
      length(k.via_services) > 0 && length(setsubtract(k.via_services, ["s3", "rds", "ec2", "logs", "secretsmanager", "sns", "sqs"])) == 0
    ])
    error_message = "Every kms_keys entry needs via_services from s3, rds, ec2, logs, secretsmanager, sns and sqs: a role may use a key only through a service."
  }
  validation {
    condition = alltrue([
      for l in var.access.log_groups :
      can(regex("^arn:aws[a-z-]*:logs:[a-z0-9-]+:[0-9]{12}:log-group:[A-Za-z0-9_./#-]+$", l.log_group_arn))
    ])
    error_message = "Every log_groups entry needs a log group ARN without wildcards or a trailing :*."
  }
  validation {
    condition = (
      length(distinct([for b in var.access.s3_buckets : "${b.bucket_arn}/${(b.prefix == null ? "" : b.prefix)}"])) == length(var.access.s3_buckets) &&
      length(distinct([for k in var.access.kms_keys : k.key_arn])) == length(var.access.kms_keys) &&
      length(distinct([for l in var.access.log_groups : l.log_group_arn])) == length(var.access.log_groups)
    )
    error_message = "Each bucket and prefix, key and log group may appear only once; combine levels with read_write."
  }
}

variable "permissions_boundary_arn" {
  description = "ARN of a permissions boundary policy for the role, or null when the organisation doesn't use one."
  type        = string
  default     = null

  validation {
    condition     = var.permissions_boundary_arn == null || can(regex("^arn:aws[a-z-]*:iam::([0-9]{12}|aws):policy/.+$", var.permissions_boundary_arn))
    error_message = "permissions_boundary_arn must be an IAM policy ARN."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId.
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
