output "key_arns" {
  description = "Key ARNs keyed by IR resource id (kms_key_arn inputs of network-vpc, data-rds, storage-s3, obs-cloudwatch)."
  value       = { for k, key in aws_kms_key.this : k => key.arn }
}

output "key_ids" {
  description = "Key IDs keyed by IR resource id."
  value       = { for k, key in aws_kms_key.this : k => key.key_id }
}

output "alias_names" {
  description = "Alias names keyed by IR resource id."
  value       = { for k, a in aws_kms_alias.this : k => a.name }
}

output "alias_arns" {
  description = "Alias ARNs keyed by IR resource id."
  value       = { for k, a in aws_kms_alias.this : k => a.arn }
}
