output "alb_arn" {
  description = "ARN of the load balancer."
  value       = aws_lb.this.arn
}

output "alb_arn_suffix" {
  description = "ARN suffix of the load balancer (the LoadBalancer dimension of CloudWatch metrics)."
  value       = aws_lb.this.arn_suffix
}

output "alb_dns_name" {
  description = "DNS name of the load balancer (target of a Route 53 alias record)."
  value       = aws_lb.this.dns_name
}

output "alb_zone_id" {
  description = "Route 53 hosted zone ID of the load balancer, for alias records."
  value       = aws_lb.this.zone_id
}

output "https_listener_arn" {
  description = "ARN of the HTTPS listener."
  value       = aws_lb_listener.https.arn
}

output "http_listener_arn" {
  description = "ARN of the HTTP-to-HTTPS redirect listener, or null when redirect_http is false."
  value       = one(aws_lb_listener.http_redirect[*].arn)
}

output "target_group_arns" {
  description = "Target group ARNs keyed by IR resource id (compute-asg target_group_arns input)."
  value       = { for k, tg in aws_lb_target_group.this : k => tg.arn }
}

output "target_group_arn_suffixes" {
  description = "Target group ARN suffixes keyed by IR resource id (the TargetGroup dimension of CloudWatch metrics)."
  value       = { for k, tg in aws_lb_target_group.this : k => tg.arn_suffix }
}
