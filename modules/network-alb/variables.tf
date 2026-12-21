# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml and wires IDs from other modules' outputs (network-vpc, security-sg, the
# certificate and the log bucket). The module re-checks names, settings and tags.
#
# Checks that involve more than one variable are preconditions on aws_lb.this (main.tf):
# validations that refer to each other in a circle are rejected by Terraform.

variable "load_balancer" {
  description = <<-EOT
    The Application Load Balancer. name ends in '-alb' (at most 32 characters). scheme is
    internet-facing (public subnets) or internal (private subnets). subnet_ids must cover at least
    two Availability Zones. deletion_protection is on unless switched off (e.g. a dev environment).
  EOT
  type = object({
    name                = string
    scheme              = string
    subnet_ids          = list(string)
    security_group_ids  = list(string)
    ir_resource_id      = string
    idle_timeout        = optional(number, 60)
    deletion_protection = optional(bool, true)
  })

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*-alb$", var.load_balancer.name)) && length(var.load_balancer.name) <= 32
    error_message = "load_balancer.name must be lowercase words joined by hyphens, ending in '-alb', at most 32 characters (config/naming.yaml)."
  }
  validation {
    # AWS reserves the "internal-" prefix for the DNS names of internal load balancers.
    condition     = !startswith(var.load_balancer.name, "internal-")
    error_message = "load_balancer.name may not start with 'internal-'."
  }
  validation {
    condition     = contains(["internet-facing", "internal"], var.load_balancer.scheme)
    error_message = "load_balancer.scheme must be internet-facing or internal."
  }
  validation {
    condition     = length(distinct(var.load_balancer.subnet_ids)) >= 2 && alltrue([for s in var.load_balancer.subnet_ids : can(regex("^subnet-[0-9a-f]{8,17}$", s))])
    error_message = "load_balancer.subnet_ids must be at least two subnet IDs (an ALB needs two Availability Zones)."
  }
  validation {
    condition     = length(var.load_balancer.security_group_ids) >= 1 && length(var.load_balancer.security_group_ids) <= 5 && alltrue([for s in var.load_balancer.security_group_ids : can(regex("^sg-[0-9a-f]{8,17}$", s))])
    error_message = "load_balancer.security_group_ids must be one to five security group IDs (from the security-sg module)."
  }
  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{0,62}$", var.load_balancer.ir_resource_id))
    error_message = "load_balancer.ir_resource_id must be an IR resource id."
  }
  validation {
    condition     = var.load_balancer.idle_timeout >= 1 && var.load_balancer.idle_timeout <= 4000 && floor(var.load_balancer.idle_timeout) == var.load_balancer.idle_timeout
    error_message = "load_balancer.idle_timeout must be a whole number of seconds from 1 to 4000."
  }
}

variable "vpc_id" {
  description = "ID of the VPC the target groups belong to (network-vpc output vpc_id)."
  type        = string

  validation {
    condition     = can(regex("^vpc-[0-9a-f]{8,17}$", var.vpc_id))
    error_message = "vpc_id must be a VPC ID."
  }
}

variable "https_listener" {
  description = <<-EOT
    The HTTPS listener: an ACM certificate ARN, the port (443) and a TLS 1.3 security policy.
    additional_certificate_arns adds certificates for more host names (SNI).
  EOT
  type = object({
    certificate_arn             = string
    port                        = optional(number, 443)
    ssl_policy                  = optional(string, "ELBSecurityPolicy-TLS13-1-2-2021-06")
    additional_certificate_arns = optional(list(string), [])
  })

  validation {
    condition = alltrue([
      for arn in concat([var.https_listener.certificate_arn], var.https_listener.additional_certificate_arns) :
      can(regex("^arn:aws[a-z-]*:acm:[a-z0-9-]+:[0-9]{12}:certificate/[0-9a-f-]+$", arn))
    ])
    error_message = "https_listener certificates must be ACM certificate ARNs."
  }
  validation {
    condition     = var.https_listener.port >= 1 && var.https_listener.port <= 65535 && floor(var.https_listener.port) == var.https_listener.port
    error_message = "https_listener.port must be a port number."
  }
  validation {
    # TLS 1.3 policies only (TLS 1.2 is the floor); see README.md.
    condition = contains([
      "ELBSecurityPolicy-TLS13-1-2-2021-06",
      "ELBSecurityPolicy-TLS13-1-2-Res-2021-06",
      "ELBSecurityPolicy-TLS13-1-3-2021-06",
    ], var.https_listener.ssl_policy)
    error_message = "https_listener.ssl_policy must be ELBSecurityPolicy-TLS13-1-2-2021-06, ELBSecurityPolicy-TLS13-1-2-Res-2021-06 or ELBSecurityPolicy-TLS13-1-3-2021-06."
  }
}

variable "redirect_http" {
  description = "Add an HTTP listener on port 80 that only redirects to HTTPS (it never forwards traffic)."
  type        = bool
  default     = true
}

variable "target_groups" {
  description = <<-EOT
    Target groups keyed by the IR id of the workload they serve (e.g. asg_app). name ends in '-tg'
    (at most 32 characters). protocol is the protocol from the load balancer to the targets.
    path_patterns and priority add a listener rule that sends matching paths to this group;
    every other request goes to var.default_target_group.
  EOT
  type = map(object({
    name                 = string
    port                 = number
    ir_resource_id       = string
    protocol             = optional(string, "HTTP")
    target_type          = optional(string, "instance")
    deregistration_delay = optional(number, 300)
    path_patterns        = optional(list(string), [])
    priority             = optional(number)
    health_check = optional(object({
      path                = optional(string, "/")
      matcher             = optional(string, "200-399")
      interval            = optional(number, 30)
      timeout             = optional(number, 5)
      healthy_threshold   = optional(number, 3)
      unhealthy_threshold = optional(number, 3)
    }), {})
  }))

  validation {
    condition     = length(var.target_groups) > 0
    error_message = "At least one target group is required."
  }
  validation {
    condition     = alltrue([for tg in values(var.target_groups) : can(regex("^[a-z0-9]+(-[a-z0-9]+)*-tg$", tg.name)) && length(tg.name) <= 32])
    error_message = "Every target group name must be lowercase words joined by hyphens, ending in '-tg', at most 32 characters."
  }
  validation {
    condition     = length(distinct([for tg in values(var.target_groups) : tg.name])) == length(var.target_groups)
    error_message = "Target group names must be unique."
  }
  validation {
    condition     = alltrue([for k, tg in var.target_groups : can(regex("^[a-z][a-z0-9_]{0,62}$", k)) && k == tg.ir_resource_id])
    error_message = "Target group keys must be IR resource ids and match each group's ir_resource_id."
  }
  validation {
    condition     = alltrue([for tg in values(var.target_groups) : tg.port >= 1 && tg.port <= 65535 && floor(tg.port) == tg.port])
    error_message = "Every target group port must be a port number."
  }
  validation {
    condition     = alltrue([for tg in values(var.target_groups) : contains(["HTTP", "HTTPS"], tg.protocol)])
    error_message = "Every target group protocol must be HTTP or HTTPS."
  }
  validation {
    condition     = alltrue([for tg in values(var.target_groups) : contains(["instance", "ip"], tg.target_type)])
    error_message = "Every target group target_type must be instance or ip."
  }
  validation {
    condition     = alltrue([for tg in values(var.target_groups) : tg.deregistration_delay >= 0 && tg.deregistration_delay <= 3600])
    error_message = "Every target group deregistration_delay must be 0 to 3600 seconds."
  }
  validation {
    condition = alltrue([
      for tg in values(var.target_groups) :
      startswith(tg.health_check.path, "/") && can(regex("^[0-9]{3}([-,][0-9]{3})*$", tg.health_check.matcher))
    ])
    error_message = "Every health check path must start with '/', and matcher must be HTTP codes such as 200 or 200-399."
  }
  validation {
    condition = alltrue([
      for tg in values(var.target_groups) :
      tg.health_check.interval >= 5 && tg.health_check.interval <= 300 &&
      tg.health_check.timeout >= 2 && tg.health_check.timeout <= 120 &&
      tg.health_check.timeout < tg.health_check.interval
    ])
    error_message = "Every health check interval must be 5 to 300 seconds, and timeout 2 to 120 seconds and shorter than the interval."
  }
  validation {
    condition = alltrue([
      for tg in values(var.target_groups) :
      tg.health_check.healthy_threshold >= 2 && tg.health_check.healthy_threshold <= 10 &&
      tg.health_check.unhealthy_threshold >= 2 && tg.health_check.unhealthy_threshold <= 10
    ])
    error_message = "Every health check threshold must be 2 to 10."
  }
  validation {
    condition = alltrue([
      for tg in values(var.target_groups) :
      length(tg.path_patterns) == 0 ? tg.priority == null : (
        tg.priority != null && try(tg.priority >= 1 && tg.priority <= 50000, false) && length(tg.path_patterns) <= 5
      )
    ])
    error_message = "A target group with path_patterns (at most 5) needs a priority from 1 to 50000; one without them takes no priority."
  }
  validation {
    condition = length(distinct(compact([for tg in values(var.target_groups) : tg.priority == null ? "" : tostring(tg.priority)]))) == length([
      for tg in values(var.target_groups) : tg if tg.priority != null
    ])
    error_message = "Listener rule priorities must be unique."
  }
}

variable "default_target_group" {
  description = "Key of var.target_groups that receives every request no path rule matches."
  type        = string
}

variable "access_logs" {
  description = <<-EOT
    Access logs (always on). bucket is an S3 bucket in the same Region whose policy lets Elastic
    Load Balancing write to it; AWS requires it to use SSE-S3 encryption. prefix is optional.
  EOT
  type = object({
    bucket = string
    prefix = optional(string)
  })

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.access_logs.bucket))
    error_message = "access_logs.bucket must be an S3 bucket name."
  }
  validation {
    # AWS rejects "AWSLogs" in the prefix and a leading or trailing slash.
    condition = var.access_logs.prefix == null || (
      can(regex("^[a-z0-9]+([/-][a-z0-9]+)*$", var.access_logs.prefix)) && !strcontains(var.access_logs.prefix, "AWSLogs")
    )
    error_message = "access_logs.prefix must be lowercase words joined by '-' or '/', without a leading or trailing '/'."
  }
}

variable "web_acl_arn" {
  description = "ARN of a regional AWS WAF web ACL to attach, or null for none."
  type        = string
  default     = null

  validation {
    condition     = var.web_acl_arn == null || can(regex("^arn:aws[a-z-]*:wafv2:[a-z0-9-]+:[0-9]{12}:regional/webacl/.+$", var.web_acl_arn))
    error_message = "web_acl_arn must be a regional WAFv2 web ACL ARN."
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
