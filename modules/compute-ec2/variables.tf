# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml (instances have only a Name tag: shop-dev-bastion-ec2) and wires IDs from
# other modules' outputs (network-vpc subnets, security-sg, security-iam-role, security-kms).
# One IR ec2_instance per call; its count gives the number of identical servers.

variable "instance" {
  description = <<-EOT
    The server(s). name ends in '-ec2'; with count > 1 each server is numbered
    (shop-dev-web-1-ec2, shop-dev-web-2-ec2). os is amazon-linux-2023, ubuntu (24.04 LTS) or
    windows (Server 2022); the module uses the latest AWS-published image for it unless ami_id pins
    one. The image is fixed when a server is created: a newer image never replaces a running
    server (see README.md). termination_protection blocks deletion through the API.
  EOT
  type = object({
    name                   = string
    ir_resource_id         = string
    instance_type          = string
    os                     = string
    count                  = optional(number, 1)
    ami_id                 = optional(string)
    root_volume_size_gb    = optional(number)
    user_data              = optional(string)
    termination_protection = optional(bool, false)
  })

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-ec2$", var.instance.name)) && length(var.instance.name) <= 250
    error_message = "instance.name must be lowercase words joined by hyphens, ending in '-ec2' (config/naming.yaml)."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.instance.ir_resource_id))
    error_message = "instance.ir_resource_id must be an IR resource id."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9]+$", var.instance.instance_type))
    error_message = "instance.instance_type must be an EC2 instance type such as t3.micro."
  }
  validation {
    condition     = contains(["amazon-linux-2023", "ubuntu", "windows"], var.instance.os)
    error_message = "instance.os must be amazon-linux-2023, ubuntu or windows (an 'unknown' OS must be resolved in review)."
  }
  validation {
    condition     = var.instance.os != "windows" || !can(regex("^([a-z]+[0-9]+g[a-z]*|a1)\\.", var.instance.instance_type))
    error_message = "Windows needs an x86_64 instance type, not a Graviton (arm64) one."
  }
  validation {
    condition     = var.instance.count >= 1 && var.instance.count <= 50 && floor(var.instance.count) == var.instance.count
    error_message = "instance.count must be 1 to 50 (the IR's limit)."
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
  description = "Private subnets to place the servers in, in turn (server 1 in the first, server 2 in the second, ...)."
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
  description = "Customer-managed KMS key for the EBS volumes (security-kms output)."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.kms_key_arn))
    error_message = "kms_key_arn must be a KMS key ARN (not an alias)."
  }
}

variable "target_group_arns" {
  description = "Load balancer target groups to register every server with (network-alb output target_group_arns), or none."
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
    module adds Name and A2IResourceId, on the servers and their volumes.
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
