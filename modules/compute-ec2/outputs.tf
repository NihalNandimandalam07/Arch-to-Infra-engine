output "instance_ids" {
  description = "IDs of the servers, in order (the InstanceId dimension of CloudWatch metrics)."
  value       = aws_instance.this[*].id
}

output "instance_arns" {
  description = "ARNs of the servers, in order."
  value       = aws_instance.this[*].arn
}

output "private_ips" {
  description = "Private IP addresses of the servers, in order."
  value       = aws_instance.this[*].private_ip
}

output "names" {
  description = "Name tags of the servers, in order."
  value       = local.names
}

output "ami_id" {
  description = "Image new servers are created from (pinned by input, or the latest for the OS at plan time)."
  value       = local.ami_id
}
