# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml ({prefix}-{env}-{component}-{account_id}-{region}, since bucket names are
# global). The module re-checks names, settings and tags. One bucket per call.
#
# Checks that involve more than one variable are preconditions on aws_s3_bucket.this (main.tf).

variable "bucket" {
  description = <<-EOT
    The bucket. name is {prefix}-{env}-{component}-{account_id}-{region} (at most 63 characters)
    and must end in this account's ID and Region. purpose comes from the IR. versioning can be
    switched off only for a logs bucket.
  EOT
  type = object({
    name           = string
    ir_resource_id = string
    purpose        = string
    versioning     = optional(bool, true)
  })

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-[0-9]{12}-[a-z]{2}(-gov)?-[a-z]+-[0-9]$", var.bucket.name)) && length(var.bucket.name) <= 63
    error_message = "bucket.name must be {prefix}-{env}-{component}-{account_id}-{region} in lowercase, at most 63 characters (config/naming.yaml)."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.bucket.ir_resource_id))
    error_message = "bucket.ir_resource_id must be an IR resource id."
  }
  validation {
    condition     = contains(["static_assets", "application_data", "logs", "backups", "other"], var.bucket.purpose)
    error_message = "bucket.purpose must be static_assets, application_data, logs, backups or other."
  }
  validation {
    condition     = var.bucket.versioning || var.bucket.purpose == "logs"
    error_message = "Versioning can be switched off only for a logs bucket."
  }
}

variable "kms_key_arn" {
  description = <<-EOT
    Customer-managed KMS key for default encryption (security-kms output). Required, except for a
    bucket that receives AWS log delivery (log_delivery), which AWS requires to use SSE-S3.
  EOT
  type        = string
  default     = null

  validation {
    condition     = var.kms_key_arn == null || can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.kms_key_arn))
    error_message = "kms_key_arn must be a KMS key ARN (not an alias)."
  }
}

variable "log_delivery" {
  description = <<-EOT
    Makes this a log bucket that AWS services write to, or null for an ordinary bucket.
      alb_prefixes            load balancer access logs (network-alb access_logs.prefix values)
      s3_access_log_prefixes  S3 server access logs of this account's other buckets
    Use "" for no prefix. Such a bucket is encrypted with SSE-S3, because AWS log delivery doesn't
    support KMS keys for these logs.
  EOT
  type = object({
    alb_prefixes           = optional(list(string), [])
    s3_access_log_prefixes = optional(list(string), [])
  })
  default = null

  validation {
    condition     = var.log_delivery == null || length(concat(try(var.log_delivery.alb_prefixes, []), try(var.log_delivery.s3_access_log_prefixes, []))) > 0
    error_message = "log_delivery needs at least one prefix (use \"\" for none)."
  }
  validation {
    # AWS rejects "AWSLogs" in a load balancer log prefix and a leading or trailing slash.
    condition = var.log_delivery == null || alltrue([
      for p in concat(try(var.log_delivery.alb_prefixes, []), try(var.log_delivery.s3_access_log_prefixes, [])) :
      p == "" || (can(regex("^[a-z0-9]+([/-][a-z0-9]+)*$", p)) && !strcontains(p, "AWSLogs"))
    ])
    error_message = "Log prefixes must be lowercase words joined by '-' or '/', without a leading or trailing '/', or \"\"."
  }
}

variable "access_logging" {
  description = "Send S3 server access logs of this bucket to a log bucket (another storage-s3 call with s3_access_log_prefixes), or null."
  type = object({
    target_bucket = string
    target_prefix = string
  })
  default = null

  validation {
    condition = var.access_logging == null || (
      can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", try(var.access_logging.target_bucket, ""))) &&
      can(regex("^[a-z0-9]+([/-][a-z0-9]+)*/$", try(var.access_logging.target_prefix, "")))
    )
    error_message = "access_logging needs a bucket name and a prefix ending in '/', such as s3/assets/."
  }
}

variable "retention" {
  description = <<-EOT
    Lifecycle settings. Old (noncurrent) versions expire after noncurrent_version_expiration_days.
    current_version_expiration_days deletes current objects (use for logs), and
    transition_to_standard_ia_days moves them to Standard-IA (at least 30 days). Unfinished
    multipart uploads are always removed after 7 days.
  EOT
  type = object({
    noncurrent_version_expiration_days = optional(number, 90)
    current_version_expiration_days    = optional(number)
    transition_to_standard_ia_days     = optional(number)
  })
  default = {}

  validation {
    condition     = var.retention.noncurrent_version_expiration_days >= 1 && floor(var.retention.noncurrent_version_expiration_days) == var.retention.noncurrent_version_expiration_days
    error_message = "retention.noncurrent_version_expiration_days must be a whole number of days, at least 1."
  }
  validation {
    condition     = var.retention.current_version_expiration_days == null || try(var.retention.current_version_expiration_days >= 1, false)
    error_message = "retention.current_version_expiration_days must be at least 1 day."
  }
  validation {
    condition     = var.retention.transition_to_standard_ia_days == null || try(var.retention.transition_to_standard_ia_days >= 30, false)
    error_message = "retention.transition_to_standard_ia_days must be at least 30 (an S3 rule)."
  }
  validation {
    condition = (
      var.retention.current_version_expiration_days == null || var.retention.transition_to_standard_ia_days == null ||
      try(var.retention.current_version_expiration_days > var.retention.transition_to_standard_ia_days, false)
    )
    error_message = "Objects must expire after they move to Standard-IA."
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
