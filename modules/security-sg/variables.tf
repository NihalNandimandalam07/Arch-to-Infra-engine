# Inputs come from the Assembly tool (DESIGN.md §9), which renders every name from
# config/naming.yaml. Security groups are usually inferred from the diagram's links
# (DESIGN.md §7.2): alb_web -> asg_app : http/8080 becomes "the app group allows tcp 8080 from the
# load balancer group". The module re-checks names, rules and tags.
#
# All groups of a workload go into one module call, so rules can refer to each other by key.

variable "vpc_id" {
  description = "ID of the VPC the security groups belong to (network-vpc output vpc_id)."
  type        = string

  validation {
    condition     = can(regex("^vpc-[0-9a-f]{8,17}$", var.vpc_id))
    error_message = "vpc_id must be a VPC ID."
  }
}

variable "security_groups" {
  description = <<-EOT
    Security groups keyed by IR resource id. name ends in '-sg'. Each rule allows one TCP or UDP
    port from (ingress) or to (egress) exactly one of: another group in this map (from_group /
    to_group, by key), an IPv4 CIDR, or a managed prefix list. There is no "all traffic" rule:
    groups start with no rules, so anything not listed is blocked. Only a group marked
    internet_facing (the one on an internet-facing load balancer) may accept traffic from
    0.0.0.0/0, and only on TCP 80 and 443. derived_from_link is the IR link the rule came from.
  EOT
  type = map(object({
    name            = string
    description     = string
    ir_resource_id  = string
    internet_facing = optional(bool, false)
    ingress = optional(list(object({
      port              = number
      protocol          = optional(string, "tcp")
      from_group        = optional(string)
      from_cidr         = optional(string)
      from_prefix_list  = optional(string)
      description       = optional(string)
      derived_from_link = optional(string)
    })), [])
    egress = optional(list(object({
      port              = number
      protocol          = optional(string, "tcp")
      to_group          = optional(string)
      to_cidr           = optional(string)
      to_prefix_list    = optional(string)
      description       = optional(string)
      derived_from_link = optional(string)
    })), [])
  }))

  # ---- groups ----

  validation {
    condition     = length(var.security_groups) > 0
    error_message = "At least one security group is required."
  }
  validation {
    condition = alltrue([
      for g in values(var.security_groups) :
      can(regex("^[a-z0-9]+(-[a-z0-9]+)*-sg$", g.name)) && length(g.name) <= 255 && !startswith(g.name, "sg-")
    ])
    error_message = "Every security group name must be lowercase words joined by hyphens, ending in '-sg', not starting with 'sg-' (AWS reserves it)."
  }
  validation {
    condition     = length(distinct([for g in values(var.security_groups) : g.name])) == length(var.security_groups)
    error_message = "Security group names must be unique."
  }
  validation {
    condition     = alltrue([for k, g in var.security_groups : can(regex("^[a-z][a-z0-9_]{0,62}$", k)) && k == g.ir_resource_id])
    error_message = "Security group keys must be IR resource ids and match each group's ir_resource_id."
  }
  validation {
    # The characters AWS accepts in security group and rule descriptions.
    condition     = alltrue([for g in values(var.security_groups) : can(regex("^[A-Za-z0-9 ._:/()#,@+=&;{}!$*\\[\\]-]{1,255}$", g.description))])
    error_message = "Every security group description must be 1 to 255 characters: letters, digits, spaces and ._-:/()#,@[]+=&;{}!$*"
  }

  # ---- rules: shape ----

  validation {
    condition = alltrue(flatten([
      # Ingress and egress rules have different attributes, so take only the shared ones first.
      for g in values(var.security_groups) : [
        for r in concat([for i in g.ingress : { protocol = i.protocol, port = i.port }], [for e in g.egress : { protocol = e.protocol, port = e.port }]) :
        contains(["tcp", "udp"], r.protocol) && r.port >= 1 && r.port <= 65535 && floor(r.port) == r.port
      ]
    ]))
    error_message = "Every rule must be protocol tcp or udp with a single port from 1 to 65535."
  }
  validation {
    condition = alltrue(flatten([
      for g in values(var.security_groups) : concat(
        [for r in g.ingress : length(compact([r.from_group, r.from_cidr, r.from_prefix_list])) == 1],
        [for r in g.egress : length(compact([r.to_group, r.to_cidr, r.to_prefix_list])) == 1],
      )
    ]))
    error_message = "Every ingress rule needs exactly one of from_group, from_cidr or from_prefix_list, and every egress rule exactly one of to_group, to_cidr or to_prefix_list."
  }
  validation {
    condition = alltrue(flatten([
      for g in values(var.security_groups) : concat(
        [for r in g.ingress : r.from_group == null || contains(keys(var.security_groups), coalesce(r.from_group, "-"))],
        [for r in g.egress : r.to_group == null || contains(keys(var.security_groups), coalesce(r.to_group, "-"))],
      )
    ]))
    error_message = "from_group and to_group must be keys of var.security_groups."
  }
  validation {
    condition = alltrue(flatten([
      for g in values(var.security_groups) : [
        for c in compact(concat([for r in g.ingress : r.from_cidr], [for r in g.egress : r.to_cidr])) :
        can(cidrhost(c, 0)) && cidrsubnet(c, 0, 0) == c
      ]
    ]))
    error_message = "Every from_cidr and to_cidr must be an IPv4 network address such as 10.0.0.0/16."
  }
  validation {
    condition = alltrue(flatten([
      for g in values(var.security_groups) : [
        for p in compact(concat([for r in g.ingress : r.from_prefix_list], [for r in g.egress : r.to_prefix_list])) :
        can(regex("^pl-[0-9a-f]{8,17}$", p))
      ]
    ]))
    error_message = "Every from_prefix_list and to_prefix_list must be a prefix list ID (pl-...)."
  }
  validation {
    condition = alltrue(flatten([
      for g in values(var.security_groups) : [
        for r in concat(
          [for i in g.ingress : { description = i.description, derived_from_link = i.derived_from_link }],
          [for e in g.egress : { description = e.description, derived_from_link = e.derived_from_link }],
        ) :
        (r.description == null || can(regex("^[A-Za-z0-9 ._:/()#,@+=&;{}!$*\\[\\]-]{1,255}$", coalesce(r.description, "-")))) &&
        (r.derived_from_link == null || can(regex("^[a-z][a-z0-9_]{0,62}$", coalesce(r.derived_from_link, "-"))))
      ]
    ]))
    error_message = "Rule descriptions must be 1 to 255 allowed characters, and derived_from_link must be an IR link id."
  }

  # ---- rules: policy (DESIGN.md D11) ----

  validation {
    # No 0.0.0.0/0 ingress except an internet-facing load balancer on TCP 80 and 443.
    condition = alltrue(flatten([
      for g in values(var.security_groups) : [
        for r in g.ingress :
        r.from_cidr == null || try(split("/", r.from_cidr)[1], "") != "0" || (
          g.internet_facing && r.protocol == "tcp" && contains([80, 443], r.port)
        )
      ]
    ]))
    error_message = "Ingress from 0.0.0.0/0 is allowed only in a group marked internet_facing, and only on TCP 80 and 443."
  }

  # ---- rules: no duplicates (rule keys in main.tf are built from these values) ----

  validation {
    condition = alltrue([
      for g in values(var.security_groups) :
      length(distinct([for r in g.ingress : "${r.protocol}/${r.port}/${coalesce(r.from_group, r.from_cidr, r.from_prefix_list, "-")}"])) == length(g.ingress) &&
      length(distinct([for r in g.egress : "${r.protocol}/${r.port}/${coalesce(r.to_group, r.to_cidr, r.to_prefix_list, "-")}"])) == length(g.egress)
    ])
    error_message = "A group can't have the same rule (protocol, port and source or destination) twice."
  }
}

variable "tags" {
  description = <<-EOT
    The mandatory tags shared by every resource (DESIGN.md §16.2): Application, Environment,
    Owner, CostCenter, ManagedBy, GeneratedBy, A2IJobId, plus any extra deployment tags. The
    module adds Name and A2IResourceId per resource, and A2ILinkId to rules derived from a link.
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
    condition     = length(setintersection(keys(var.tags), ["Name", "A2IResourceId", "A2ILinkId"])) == 0
    error_message = "tags may not include Name, A2IResourceId or A2ILinkId; the module sets them per resource."
  }
  validation {
    condition     = lookup(var.tags, "ManagedBy", "") == "terraform" && lookup(var.tags, "GeneratedBy", "") == "arch-to-infra-engine"
    error_message = "tags ManagedBy must be 'terraform' and GeneratedBy must be 'arch-to-infra-engine'."
  }
}
