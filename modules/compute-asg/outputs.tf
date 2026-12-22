output "autoscaling_group_name" {
  description = "Name of the Auto Scaling group (the AutoScalingGroupName dimension of CloudWatch metrics)."
  value       = aws_autoscaling_group.this.name
}

output "autoscaling_group_arn" {
  description = "ARN of the Auto Scaling group."
  value       = aws_autoscaling_group.this.arn
}

output "launch_template_id" {
  description = "ID of the launch template."
  value       = aws_launch_template.this.id
}

output "launch_template_latest_version" {
  description = "Latest version of the launch template."
  value       = aws_launch_template.this.latest_version
}

output "ami_id" {
  description = "Image the servers run (pinned by input, or the latest for the OS at plan time)."
  value       = local.ami_id
}
