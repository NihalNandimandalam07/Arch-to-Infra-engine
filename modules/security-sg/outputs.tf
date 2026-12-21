output "security_group_ids" {
  description = "Security group IDs keyed by IR resource id (inputs of network-alb, compute-asg and data-rds)."
  value       = { for k, g in aws_security_group.this : k => g.id }
}

output "security_group_arns" {
  description = "Security group ARNs keyed by IR resource id."
  value       = { for k, g in aws_security_group.this : k => g.arn }
}

output "ingress_rule_ids" {
  description = "Ingress rule IDs keyed by <group>/<protocol>/<port>/<source>."
  value       = { for k, r in aws_vpc_security_group_ingress_rule.this : k => r.security_group_rule_id }
}

output "egress_rule_ids" {
  description = "Egress rule IDs keyed by <group>/<protocol>/<port>/<destination>."
  value       = { for k, r in aws_vpc_security_group_egress_rule.this : k => r.security_group_rule_id }
}
