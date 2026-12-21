output "role_arn" {
  description = "ARN of the role."
  value       = aws_iam_role.this.arn
}

output "role_name" {
  description = "Name of the role."
  value       = aws_iam_role.this.name
}

output "instance_profile_name" {
  description = "Name of the instance profile (compute-ec2 and compute-asg input), or null for a role not assumed by EC2."
  value       = one(aws_iam_instance_profile.this[*].name)
}

output "instance_profile_arn" {
  description = "ARN of the instance profile, or null for a role not assumed by EC2."
  value       = one(aws_iam_instance_profile.this[*].arn)
}
