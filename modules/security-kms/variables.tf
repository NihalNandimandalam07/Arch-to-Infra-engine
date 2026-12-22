# Inputs come from the Assembly tool (DESIGN.md §9), which renders every alias from
# config/naming.yaml (alias/{prefix}-{env}-{component}). The module re-checks aliases, settings
# and tags. All the keys of a workload go into one module call.

variable "keys" {
  description = <<-EOT
    Customer-managed KMS keys keyed by IR resource id. alias is the key's name
    (alias/{prefix}-{env}-{component}). service_access lets an AWS service use the key directly,
    which some services need in the key policy itself:
      cloudwatch_logs  CloudWatch Logs encrypts log groups named /{Application}/{Environment}/...
                       and the workload's RDS log groups /aws/rds/instance/{Application}-{Environment}-...
      autoscaling      the Auto Scaling service-linked role launches instances with encrypted EBS
    Everything else (S3, RDS, EBS from your own roles) uses the key through IAM policies, which
    the security-iam-role module writes with kms:ViaService.
  EOT
  type = map(object({
    alias                   = string
    description             = string
    ir_resource_id          = string
    service_access          = optional(list(string), [])
    rotation_period_in_days = optional(number, 365)
    deletion_window_in_days = optional(number, 30)
  }))

  validation {
    condition     = length(var.keys) > 0
    error_message = "At least one key is required."
  }
  validation {
    condition = alltrue([
      for k in values(var.keys) :
      can(regex("^alias/[a-z0-9]+(-[a-z0-9]+)*$", k.alias)) && length(k.alias) <= 256 && !startswith(k.alias, "alias/aws")
    ])
    error_message = "Every alias must be alias/ followed by lowercase words joined by hyphens (config/naming.yaml), and may not start with alias/aws (AWS reserves it)."
  }
  validation {
    condition     = length(distinct([for k in values(var.keys) : k.alias])) == length(var.keys)
    error_message = "Aliases must be unique."
  }
  validation {
    condition     = alltrue([for id, k in var.keys : can(regex("^[a-z][a-z0-9_]{0,62}$", id)) && id == k.ir_resource_id])
    error_message = "Key map keys must be IR resource ids and match each key's ir_resource_id."
  }
  validation {
    condition     = alltrue([for k in values(var.keys) : length(trimspace(k.description)) > 0 && length(k.description) <= 256])
    error_message = "Every key needs a description of at most 256 characters."
  }
  validation {
    condition = alltrue([
      for k in values(var.keys) :
      length(setsubtract(k.service_access, ["cloudwatch_logs", "autoscaling"])) == 0 && length(distinct(k.service_access)) == length(k.service_access)
    ])
    error_message = "service_access may contain only cloudwatch_logs and autoscaling, each at most once."
  }
  validation {
    condition = alltrue([
      for k in values(var.keys) :
      k.rotation_period_in_days >= 90 && k.rotation_period_in_days <= 2560 && floor(k.rotation_period_in_days) == k.rotation_period_in_days
    ])
    error_message = "rotation_period_in_days must be a whole number from 90 to 2560 (rotation is always on)."
  }
  validation {
    condition = alltrue([
      for k in values(var.keys) :
      k.deletion_window_in_days >= 7 && k.deletion_window_in_days <= 30 && floor(k.deletion_window_in_days) == k.deletion_window_in_days
    ])
    error_message = "deletion_window_in_days must be a whole number from 7 to 30."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId per key. Application and Environment also limit which log
    groups CloudWatch Logs may encrypt.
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
