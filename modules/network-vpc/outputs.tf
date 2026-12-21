output "vpc_id" {
  description = "ID of the VPC."
  value       = aws_vpc.this.id
}

output "vpc_cidr_block" {
  description = "IPv4 CIDR block of the VPC."
  value       = aws_vpc.this.cidr_block
}

output "subnet_ids" {
  description = "Subnet IDs keyed by IR resource id."
  value       = { for k, s in aws_subnet.this : k => s.id }
}

output "subnet_ids_by_tier" {
  description = "Subnet IDs grouped by tier (public, private_app, private_data), in key order."
  value = {
    for tier in ["public", "private_app", "private_data"] :
    tier => [for k in sort(keys(var.subnets)) : aws_subnet.this[k].id if var.subnets[k].tier == tier]
  }
}

output "internet_gateway_id" {
  description = "ID of the internet gateway, or null when there is none."
  value       = one(aws_internet_gateway.this[*].id)
}

output "nat_gateway_ids" {
  description = "NAT gateway IDs keyed by IR resource id."
  value       = { for k, n in aws_nat_gateway.this : k => n.id }
}

output "nat_public_ips" {
  description = "Public IP of each NAT gateway, keyed by IR resource id (for allow-listing outbound traffic)."
  value       = { for k, e in aws_eip.nat : k => e.public_ip }
}

output "route_table_ids" {
  description = "Route table IDs keyed by var.route_tables key."
  value       = { for k, rt in aws_route_table.this : k => rt.id }
}

output "default_security_group_id" {
  description = "ID of the VPC's default security group (no rules; don't use it)."
  value       = aws_default_security_group.this.id
}

output "flow_log_id" {
  description = "ID of the VPC flow log."
  value       = aws_flow_log.this.id
}

output "flow_log_group_arn" {
  description = "ARN of the CloudWatch log group receiving the flow logs."
  value       = aws_cloudwatch_log_group.flow_logs.arn
}
