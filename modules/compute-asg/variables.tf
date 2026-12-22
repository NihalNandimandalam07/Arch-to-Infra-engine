# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml (the group and its launch template share a component: shop-dev-app-asg and
# shop-dev-app-lt) and wires IDs from other modules' outputs (network-vpc app subnets,
# security-sg, security-kms, security-iam-role, network-alb target groups). One group per call.

variable "autoscaling_group" {
  description = <<-EOT
    The Auto Scaling group. name ends in '-asg', launch_template_name in '-lt'. Sizes come from the
    IR (min_size <= desired_capacity <= max_size). With cpu_scaling on, a target-tracking policy
    keeps average CPU near cpu_target_percent; off leaves the size fixed at desired_capacity.
  EOT
  type = object({
    name                      = string
    launch_template_name      = string
    ir_resource_id            = string
    min_size                  = number
    max_size                  = number
    desired_capacity          = optional(number)
    cpu_scaling               = optional(bool, true)
    cpu_target_percent        = optional(number, 60)
    health_check_grace_period = optional(number, 300)
  })

  validation {
    condition = (
      can(regex("^[a-z0-9]+(-[a-z0-9]+)*-asg$", var.autoscaling_group.name)) && length(var.autoscaling_group.name) <= 255 &&
      can(regex("^[a-z0-9]+(-[a-z0-9]+)*-lt$", var.autoscaling_group.launch_template_name)) && length(var.autoscaling_group.launch_template_name) <= 128
    )
    error_message = "autoscaling_group.name must end in '-asg' and launch_template_name in '-lt', both lowercase words joined by hyphens (config/naming.yaml)."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.autoscaling_group.ir_resource_id))
    error_message = "autoscaling_group.ir_resource_id must be an IR resource id."
  }
  validation {
    # The same rule as the IR validator's asg_capacity check.
    condition = (
      var.autoscaling_group.min_size >= 0 && var.autoscaling_group.max_size >= 1 && var.autoscaling_group.max_size <= 100 &&
      var.autoscaling_group.min_size <= var.autoscaling_group.max_size &&
      (var.autoscaling_group.desired_capacity == null || try(
        var.autoscaling_group.desired_capacity >= var.autoscaling_group.min_size &&
        var.autoscaling_group.desired_capacity <= var.autoscaling_group.max_size, false
      ))
    )
    error_message = "autoscaling_group sizes must satisfy 0 <= min_size <= desired_capacity <= max_size <= 100, with max_size at least 1."
  }
  validation {
    condition     = var.autoscaling_group.cpu_target_percent >= 10 && var.autoscaling_group.cpu_target_percent <= 90
    error_message = "autoscaling_group.cpu_target_percent must be 10 to 90."
  }
  validation {
    condition     = var.autoscaling_group.health_check_grace_period >= 0 && var.autoscaling_group.health_check_grace_period <= 7200
    error_message = "autoscaling_group.health_check_grace_period must be 0 to 7200 seconds."
  }
}

variable "instance" {
  description = <<-EOT
    The servers. os is amazon-linux-2023, ubuntu (24.04 LTS) or windows (Server 2022); the module
    looks up the latest AWS-published image for it in SSM Parameter Store, unless ami_id pins one.
    Graviton instance types (t4g, m7g, ...) get the arm64 image. user_data is a plain-text script
    run at first boot.
  EOT
  type = object({
    instance_type       = string
    os                  = string
    ami_id              = optional(string)
    root_volume_size_gb = optional(number)
    user_data           = optional(string)
  })

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9]+$", var.instance.instance_type))
    error_message = "instance.instance_type must be an EC2 instance type such as t3.medium."
  }
  validation {
    condition     = contains(["amazon-linux-2023", "ubuntu", "windows"], var.instance.os)
    error_message = "instance.os must be amazon-linux-2023, ubuntu or windows (an 'unknown' OS must be resolved in review)."
  }
  validation {
    # Windows Server images are x86_64 only.
    condition     = var.instance.os != "windows" || !can(regex("^([a-z]+[0-9]+g[a-z]*|a1)\\.", var.instance.instance_type))
    error_message = "Windows needs an x86_64 instance type, not a Graviton (arm64) one."
  }
  validation {
    condition     = var.instance.ami_id == null || can(regex("^ami-[0-9a-f]{8,17}$", coalesce(var.instance.ami_id, "-")))
    error_message = "instance.ami_id must be an AMI ID, or null to use the latest image for the OS."
  }
  validation {
    condition     = var.instance.root_volume_size_gb == null || try(var.instance.root_volume_size_gb >= 8 && var.instance.root_volume_size_gb <= 16384, false)
    error_message = "instance.root_volume_size_gb must be 8 to 16384 GB."
  }
  validation {
    condition     = var.instance.user_data == null || try(length(base64encode(var.instance.user_data)) <= 16384, false)
    error_message = "instance.user_data must be at most 16 KB once base64-encoded (an EC2 limit)."
  }
}

variable "subnet_ids" {
  description = "Private app-tier subnets, one per Availability Zone to spread across (network-vpc subnet_ids_by_tier[\"private_app\"])."
  type        = list(string)

  validation {
    condition     = length(distinct(var.subnet_ids)) >= 1 && alltrue([for s in var.subnet_ids : can(regex("^subnet-[0-9a-f]{8,17}$", s))])
    error_message = "subnet_ids must be one or more subnet IDs."
  }
}

variable "security_group_ids" {
  description = "Security groups of the servers (security-sg output)."
  type        = list(string)

  validation {
    condition     = length(var.security_group_ids) >= 1 && length(var.security_group_ids) <= 5 && alltrue([for s in var.security_group_ids : can(regex("^sg-[0-9a-f]{8,17}$", s))])
    error_message = "security_group_ids must be one to five security group IDs."
  }
}

variable "instance_profile_name" {
  description = "Instance profile the servers run with (security-iam-role output instance_profile_name)."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-role$", var.instance_profile_name)) && length(var.instance_profile_name) <= 128
    error_message = "instance_profile_name must be the name of a security-iam-role instance profile (ends in '-role')."
  }
}

variable "kms_key_arn" {
  description = "Customer-managed KMS key for the EBS volumes (security-kms output; the key needs service_access = [\"autoscaling\"])."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.kms_key_arn))
    error_message = "kms_key_arn must be a KMS key ARN (not an alias)."
  }
}

variable "target_group_arns" {
  description = "Load balancer target groups to register the servers with (network-alb output target_group_arns), or none."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for t in var.target_group_arns : can(regex("^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:targetgroup/.+$", t))])
    error_message = "target_group_arns must be target group ARNs."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId, and puts the tags on the servers and their volumes too.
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
