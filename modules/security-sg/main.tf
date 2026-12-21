# Approved module: security-sg. The security groups of a workload and their rules, one rule per
# allowed port and peer. See README.md.

locals {
  group_names = { for k, g in var.security_groups : k => g.name }

  # One entry per rule. The key is built from what the rule allows (not its position in the
  # list), so removing one rule never recreates the others.
  ingress = merge([
    for k, g in var.security_groups : {
      for r in g.ingress :
      "${k}/${r.protocol}/${r.port}/${coalesce(r.from_group, r.from_cidr, r.from_prefix_list)}" => merge(r, {
        group = k
        peer  = r.from_group != null ? local.group_names[r.from_group] : coalesce(r.from_cidr, r.from_prefix_list)
      })
    }
  ]...)

  egress = merge([
    for k, g in var.security_groups : {
      for r in g.egress :
      "${k}/${r.protocol}/${r.port}/${coalesce(r.to_group, r.to_cidr, r.to_prefix_list)}" => merge(r, {
        group = k
        peer  = r.to_group != null ? local.group_names[r.to_group] : coalesce(r.to_cidr, r.to_prefix_list)
      })
    }
  ]...)
}

# ---- Security groups -------------------------------------------------------------------------

resource "aws_security_group" "this" {
  #checkov:skip=CKV2_AWS_5:Groups are attached by the modules of the resources that use them (network-alb, compute-asg, data-rds).
  for_each = var.security_groups

  name        = each.value.name
  description = each.value.description
  vpc_id      = var.vpc_id

  # Rules are separate resources below. Terraform also removes the allow-all egress rule AWS adds
  # to a new group, so a group allows nothing until a rule says otherwise.
  revoke_rules_on_delete = true

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })
}

# ---- Rules -----------------------------------------------------------------------------------

resource "aws_vpc_security_group_ingress_rule" "this" {
  #checkov:skip=CKV_AWS_260:0.0.0.0/0 on port 80 is allowed only for an internet_facing group (the HTTP-to-HTTPS redirect); variables.tf enforces it.
  for_each = local.ingress

  security_group_id = aws_security_group.this[each.value.group].id
  ip_protocol       = each.value.protocol
  from_port         = each.value.port
  to_port           = each.value.port

  referenced_security_group_id = each.value.from_group == null ? null : aws_security_group.this[each.value.from_group].id
  cidr_ipv4                    = each.value.from_cidr
  prefix_list_id               = each.value.from_prefix_list

  description = coalesce(each.value.description, "${upper(each.value.protocol)} ${each.value.port} from ${each.value.peer}")

  tags = merge(
    var.tags,
    { Name = var.security_groups[each.value.group].name, A2IResourceId = var.security_groups[each.value.group].ir_resource_id },
    each.value.derived_from_link == null ? {} : { A2ILinkId = each.value.derived_from_link },
  )
}

resource "aws_vpc_security_group_egress_rule" "this" {
  for_each = local.egress

  security_group_id = aws_security_group.this[each.value.group].id
  ip_protocol       = each.value.protocol
  from_port         = each.value.port
  to_port           = each.value.port

  referenced_security_group_id = each.value.to_group == null ? null : aws_security_group.this[each.value.to_group].id
  cidr_ipv4                    = each.value.to_cidr
  prefix_list_id               = each.value.to_prefix_list

  description = coalesce(each.value.description, "${upper(each.value.protocol)} ${each.value.port} to ${each.value.peer}")

  tags = merge(
    var.tags,
    { Name = var.security_groups[each.value.group].name, A2IResourceId = var.security_groups[each.value.group].ir_resource_id },
    each.value.derived_from_link == null ? {} : { A2ILinkId = each.value.derived_from_link },
  )
}
