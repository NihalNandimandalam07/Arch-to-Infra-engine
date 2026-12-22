variable "log_groups" {
  description = <<-EOT
    Log groups, keyed by IR id (DESIGN.md §16.1 path-style names, /{prefix}/{env}/{component}).
    Each is encrypted with kms_key_arn. deletion_protection blocks deletion, including by
    Terraform, until it is switched off; it must stay on in prod. Flow logs and RDS logs are made
    by network-vpc and data-rds, not here.
  EOT
  type = map(object({
    name                = string
    ir_resource_id      = string
    retention_days      = optional(number, 365)
    deletion_protection = optional(bool, true)
  }))
  default = {}

  validation {
    condition = alltrue([
      for g in values(var.log_groups) :
      can(regex("^/[a-z0-9]+/[a-z0-9]+/[a-z0-9]+(-[a-z0-9]+)*$", g.name)) && length(g.name) <= 512
    ])
    error_message = "Each log group name must follow the naming convention /{prefix}/{env}/{component}, e.g. /shop/dev/app (config/naming.yaml)."
  }
  validation {
    condition     = alltrue([for g in values(var.log_groups) : can(regex("^[a-z][a-z0-9_]{0,62}$", g.ir_resource_id))])
    error_message = "Each log group ir_resource_id must be an IR id (lowercase letters, digits and underscores)."
  }
  validation {
    condition = alltrue([
      for g in values(var.log_groups) : contains(
        [1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653],
        g.retention_days
      )
    ])
    error_message = "Each retention_days must be a CloudWatch Logs retention value (1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653). Logs are never kept forever."
  }
}

variable "kms_key_arn" {
  description = "Customer-managed key for the log groups: security-kms output key_arns (a key with cloudwatch_logs access). Needed when log_groups is not empty."
  type        = string
  default     = null

  validation {
    condition     = var.kms_key_arn == null || can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.kms_key_arn))
    error_message = "kms_key_arn must be a KMS key ARN (arn:aws:kms:<region>:<account>:key/<id>), not an alias."
  }
}

variable "alarms" {
  description = <<-EOT
    Alarms, keyed by IR id. Each watches one metric of one target:
      target = {type, id, load_balancer_arn}, where type and id are
        autoscaling_group  the group name (compute-asg)
        ec2_instance       an instance ID (compute-ec2)
        rds_instance       the DB instance identifier (data-rds)
        alb                the load balancer ARN (network-alb)
        target_group       the target group ARN, plus load_balancer_arn of its load balancer
      metric = one of the metrics the module knows for that target type (see README.md). The
        module fills in the namespace, dimensions, statistic, comparison and missing-data
        handling for it; statistic, comparison and treat_missing_data override them.
      threshold, period (seconds, a multiple of 60) x evaluation_periods (at most one day),
      datapoints_to_alarm (defaults to evaluation_periods).
  EOT
  type = map(object({
    name           = string
    ir_resource_id = string
    description    = string
    target = object({
      type              = string
      id                = string
      load_balancer_arn = optional(string)
    })
    metric              = string
    threshold           = number
    statistic           = optional(string)
    comparison          = optional(string)
    period              = optional(number, 300)
    evaluation_periods  = optional(number, 3)
    datapoints_to_alarm = optional(number)
    treat_missing_data  = optional(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for a in values(var.alarms) : can(regex("^[a-z0-9]+(-[a-z0-9]+)*-alarm$", a.name)) && length(a.name) <= 255
    ])
    error_message = "Each alarm name must follow the naming convention {prefix}-{env}-{component}-alarm (config/naming.yaml)."
  }
  validation {
    condition     = alltrue([for a in values(var.alarms) : can(regex("^[a-z][a-z0-9_]{0,62}$", a.ir_resource_id))])
    error_message = "Each alarm ir_resource_id must be an IR id (lowercase letters, digits and underscores)."
  }
  validation {
    condition     = alltrue([for a in values(var.alarms) : length(trimspace(a.description)) > 0 && length(a.description) <= 1024])
    error_message = "Each alarm needs a description (at most 1024 characters): it is what the on-call engineer reads first."
  }
  validation {
    condition     = alltrue([for a in values(var.alarms) : contains(keys(local.target_id_patterns), a.target.type)])
    error_message = "Each alarm target.type must be autoscaling_group, ec2_instance, rds_instance, alb or target_group."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) : can(regex(lookup(local.target_id_patterns, a.target.type, "^$"), a.target.id))
    ])
    error_message = "Each alarm target.id must match its type: an ASG name ending in -asg, an instance ID (i-...), an RDS identifier ending in -rds, a load balancer ARN or a target group ARN."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.target.type == "target_group"
      ? can(regex("^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:loadbalancer/app/.+$", a.target.load_balancer_arn))
      : a.target.load_balancer_arn == null
    ])
    error_message = "target.load_balancer_arn is required for a target_group alarm (CloudWatch reports target group metrics per load balancer) and is not allowed for other types."
  }
  validation {
    condition     = alltrue([for a in values(var.alarms) : can(local.metrics[a.target.type][a.metric])])
    error_message = "Each alarm metric must be one the module knows for its target type (see README.md), e.g. CPUUtilization for an autoscaling_group or FreeStorageSpace for an rds_instance."
  }
  validation {
    condition     = alltrue([for a in values(var.alarms) : a.threshold >= 0])
    error_message = "Each alarm threshold must be zero or more: every metric the module knows is a count, a size, a time or a percentage."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.statistic == null || contains(["SampleCount", "Average", "Sum", "Minimum", "Maximum"], coalesce(a.statistic, "Average"))
    ])
    error_message = "Each alarm statistic must be SampleCount, Average, Sum, Minimum or Maximum."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.comparison == null || contains(
        ["GreaterThanThreshold", "GreaterThanOrEqualToThreshold", "LessThanThreshold", "LessThanOrEqualToThreshold"],
        coalesce(a.comparison, "GreaterThanThreshold")
      )
    ])
    error_message = "Each alarm comparison must be GreaterThanThreshold, GreaterThanOrEqualToThreshold, LessThanThreshold or LessThanOrEqualToThreshold."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.treat_missing_data == null || contains(["missing", "ignore", "breaching", "notBreaching"], coalesce(a.treat_missing_data, "missing"))
    ])
    error_message = "Each alarm treat_missing_data must be missing, ignore, breaching or notBreaching."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.period >= 60 && a.period % 60 == 0 && a.evaluation_periods >= 1 && a.period * a.evaluation_periods <= 86400
    ])
    error_message = "Each alarm period must be a whole number of minutes (60, 120, ... seconds), with at least one evaluation period and period x evaluation_periods at most one day (86400 seconds)."
  }
  validation {
    condition = alltrue([
      for a in values(var.alarms) :
      a.datapoints_to_alarm == null || (
        coalesce(a.datapoints_to_alarm, 1) >= 1 && coalesce(a.datapoints_to_alarm, 1) <= a.evaluation_periods
      )
    ])
    error_message = "Each alarm datapoints_to_alarm must be between 1 and evaluation_periods."
  }
}

variable "alarm_topic_arns" {
  description = <<-EOT
    SNS topics notified when an alarm fires (and when it clears, if notify_on_ok). Empty means the
    alarms are only visible in the console; the README explains why a topic is recommended.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition = length(var.alarm_topic_arns) <= 5 && alltrue([
      for t in var.alarm_topic_arns : can(regex("^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}$", t))
    ])
    error_message = "alarm_topic_arns must be at most 5 SNS topic ARNs (arn:aws:sns:<region>:<account>:<topic>)."
  }
}

variable "notify_on_ok" {
  description = "Also notify alarm_topic_arns when an alarm returns to OK."
  type        = bool
  default     = true
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId per log group and alarm.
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
