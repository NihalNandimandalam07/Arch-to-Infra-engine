output "db_instance_identifier" {
  description = "Identifier of the instance (the DBInstanceIdentifier dimension of CloudWatch metrics)."
  value       = aws_db_instance.this.identifier
}

output "db_instance_arn" {
  description = "ARN of the instance."
  value       = aws_db_instance.this.arn
}

output "db_instance_resource_id" {
  description = "Resource ID of the instance, used in IAM database authentication policies (rds-db:connect)."
  value       = aws_db_instance.this.resource_id
}

output "endpoint_address" {
  description = "Host name applications connect to."
  value       = aws_db_instance.this.address
}

output "port" {
  description = "Port applications connect to."
  value       = aws_db_instance.this.port
}

output "master_user_secret_arn" {
  description = "ARN of the Secrets Manager secret holding the master password (managed and rotated by RDS)."
  value       = one(aws_db_instance.this.master_user_secret[*].secret_arn)
}

output "log_group_names" {
  description = "CloudWatch log groups of the database, keyed by log type."
  value       = { for k, g in aws_cloudwatch_log_group.this : k => g.name }
}
