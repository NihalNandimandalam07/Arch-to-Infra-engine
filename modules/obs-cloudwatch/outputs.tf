output "log_group_names" {
  description = "Log group names, by IR id (for the CloudWatch agent configuration in user data)."
  value       = { for k, g in aws_cloudwatch_log_group.this : k => g.name }
}

output "log_group_arns" {
  description = "Log group ARNs, by IR id (for security-iam-role access.log_groups)."
  value       = { for k, g in aws_cloudwatch_log_group.this : k => g.arn }
}

output "alarm_arns" {
  description = "Alarm ARNs, by IR id."
  value       = { for k, a in aws_cloudwatch_metric_alarm.this : k => a.arn }
}

output "alarm_names" {
  description = "Alarm names, by IR id."
  value       = { for k, a in aws_cloudwatch_metric_alarm.this : k => a.alarm_name }
}
