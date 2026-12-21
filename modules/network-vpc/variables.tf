# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml. The module re-checks names and tags so that nothing generated outside the
# convention can be deployed through it. Map keys are the IR resource ids.
#
# Checks that involve more than one variable are preconditions on aws_vpc.this (main.tf):
# validations that refer to each other in a circle are rejected by Terraform.

variable "vpc" {
  description = "The VPC: AWS name (…-vpc), IPv4 CIDR (/16 to /28) and IR resource id."
  type = object({
    name           = string
    cidr           = string
    ir_resource_id = string
  })

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-vpc$", var.vpc.name)) && length(var.vpc.name) <= 255
    error_message = "vpc.name must be lowercase words joined by hyphens, ending in '-vpc' (config/naming.yaml)."
  }
  validation {
    condition     = can(cidrhost(var.vpc.cidr, 0)) && tonumber(try(split("/", var.vpc.cidr)[1], 0)) >= 16 && tonumber(try(split("/", var.vpc.cidr)[1], 0)) <= 28
    error_message = "vpc.cidr must be an IPv4 CIDR block between /16 and /28."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.vpc.ir_resource_id))
    error_message = "vpc.ir_resource_id must be an IR resource id."
  }
}

variable "subnets" {
  description = <<-EOT
    Subnets keyed by IR resource id. tier is public, private_app or private_data. route_table is a
    key of var.route_tables.
  EOT
  type = map(object({
    name              = string
    cidr              = string
    availability_zone = string
    tier              = string
    route_table       = string
    ir_resource_id    = string
  }))

  validation {
    condition     = length(var.subnets) > 0
    error_message = "At least one subnet is required."
  }
  validation {
    condition     = alltrue([for s in values(var.subnets) : can(regex("^[a-z0-9]+(-[a-z0-9]+)*-snet$", s.name))])
    error_message = "Every subnet name must be lowercase words joined by hyphens, ending in '-snet'."
  }
  validation {
    condition     = alltrue([for s in values(var.subnets) : contains(["public", "private_app", "private_data"], s.tier)])
    error_message = "Every subnet tier must be public, private_app or private_data."
  }
  validation {
    condition     = alltrue([for s in values(var.subnets) : can(cidrhost(s.cidr, 0)) && cidrsubnet(s.cidr, 0, 0) == s.cidr])
    error_message = "Every subnet cidr must be a valid IPv4 network address (e.g. 10.0.1.0/24)."
  }
  validation {
    condition     = alltrue([for s in values(var.subnets) : can(regex("^[a-z]{2}(-gov)?-[a-z]+-[0-9][a-z]$", s.availability_zone))])
    error_message = "Every subnet availability_zone must be a zone name such as us-east-1a."
  }
  validation {
    condition     = alltrue([for k, s in var.subnets : can(regex("^[a-z][a-z0-9_]{0,62}$", k)) && k == s.ir_resource_id])
    error_message = "Subnet keys must be IR resource ids and match each subnet's ir_resource_id."
  }
  validation {
    condition     = length(distinct([for s in values(var.subnets) : s.name])) == length(var.subnets)
    error_message = "Subnet names must be unique."
  }
}

variable "internet_gateway" {
  description = "The internet gateway (…-igw), or null for a VPC without one."
  type = object({
    name           = string
    ir_resource_id = string
  })
  default = null

  validation {
    condition     = var.internet_gateway == null || can(regex("^[a-z0-9]+(-[a-z0-9]+)*-igw$", var.internet_gateway.name))
    error_message = "internet_gateway.name must be lowercase words joined by hyphens, ending in '-igw'."
  }
}

variable "nat_gateways" {
  description = "NAT gateways keyed by IR resource id; subnet is the key of the public subnet that holds it."
  type = map(object({
    name           = string
    subnet         = string
    ir_resource_id = string
  }))
  default = {}

  validation {
    condition     = alltrue([for n in values(var.nat_gateways) : can(regex("^[a-z0-9]+(-[a-z0-9]+)*-nat$", n.name))])
    error_message = "Every NAT gateway name must be lowercase words joined by hyphens, ending in '-nat'."
  }
  validation {
    condition     = alltrue([for k, n in var.nat_gateways : k == n.ir_resource_id])
    error_message = "NAT gateway keys must match each NAT gateway's ir_resource_id."
  }
}

variable "route_tables" {
  description = <<-EOT
    Route tables keyed by a name the Assembly tool chooses. A table used by public subnets gets a
    default route to the internet gateway. A private table gets a default route to nat_gateway
    (a key of var.nat_gateways) when set, and no internet route otherwise (e.g. the data tier).
  EOT
  type = map(object({
    name        = string
    nat_gateway = optional(string)
  }))

  validation {
    condition     = alltrue([for rt in values(var.route_tables) : can(regex("^[a-z0-9]+(-[a-z0-9]+)*-rt$", rt.name))])
    error_message = "Every route table name must be lowercase words joined by hyphens, ending in '-rt'."
  }
}

variable "flow_logs" {
  description = <<-EOT
    VPC flow logs to CloudWatch Logs (always on). log_group_name is path-style (/prefix/env/…),
    role_name ends in '-role', and kms_key_arn is a customer-managed key whose policy lets
    CloudWatch Logs use it.
  EOT
  type = object({
    log_group_name = string
    role_name      = string
    kms_key_arn    = string
    retention_days = optional(number, 365)
    traffic_type   = optional(string, "ALL")
  })

  validation {
    condition     = can(regex("^/[a-z0-9]+(-[a-z0-9]+)*(/[a-z0-9]+(-[a-z0-9]+)*)+$", var.flow_logs.log_group_name))
    error_message = "flow_logs.log_group_name must be a path such as /shop/dev/main-vpc-flow."
  }
  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-role$", var.flow_logs.role_name)) && length(var.flow_logs.role_name) <= 64
    error_message = "flow_logs.role_name must be lowercase words joined by hyphens, ending in '-role', at most 64 characters."
  }
  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.flow_logs.kms_key_arn))
    error_message = "flow_logs.kms_key_arn must be a KMS key ARN (not an alias)."
  }
  validation {
    condition     = contains([90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.flow_logs.retention_days)
    error_message = "flow_logs.retention_days must be a CloudWatch retention value of at least 90 days."
  }
  validation {
    condition     = contains(["ALL", "ACCEPT", "REJECT"], var.flow_logs.traffic_type)
    error_message = "flow_logs.traffic_type must be ALL, ACCEPT or REJECT."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId per resource.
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
