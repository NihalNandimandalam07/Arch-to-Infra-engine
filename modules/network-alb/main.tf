# Approved module: network-alb. An Application Load Balancer that serves HTTPS only, with target
# groups, path rules, access logs and an optional WAF web ACL. See README.md.

locals {
  alb_tags = merge(var.tags, { Name = var.load_balancer.name, A2IResourceId = var.load_balancer.ir_resource_id })

  path_rules = { for k, tg in var.target_groups : k => tg if length(tg.path_patterns) > 0 }
}

# ---- Load balancer ---------------------------------------------------------------------------

resource "aws_lb" "this" {
  #checkov:skip=CKV2_AWS_28:WAF is optional (var.web_acl_arn); whether a workload needs it is a Standards policy decision.
  #checkov:skip=CKV2_AWS_76:The web ACL's rules (e.g. the Log4j managed rule group) belong to whoever supplies var.web_acl_arn.
  name               = var.load_balancer.name
  load_balancer_type = "application"
  internal           = var.load_balancer.scheme == "internal"
  subnets            = var.load_balancer.subnet_ids
  security_groups    = var.load_balancer.security_group_ids
  ip_address_type    = "ipv4"

  idle_timeout               = var.load_balancer.idle_timeout
  enable_deletion_protection = var.load_balancer.deletion_protection
  enable_http2               = true

  # Request hardening: drop headers that aren't valid HTTP, refuse requests that could smuggle
  # a second request (desync), keep the client address in X-Forwarded-For, and fail closed if
  # WAF is attached but unavailable.
  drop_invalid_header_fields = true
  desync_mitigation_mode     = "defensive"
  xff_header_processing_mode = "append"
  enable_waf_fail_open       = false

  access_logs {
    enabled = true
    bucket  = var.access_logs.bucket
    prefix  = var.access_logs.prefix
  }

  tags = local.alb_tags

  lifecycle {
    precondition {
      condition     = contains(keys(var.target_groups), var.default_target_group)
      error_message = "default_target_group must be a key of var.target_groups."
    }
    precondition {
      condition     = length(try(var.target_groups[var.default_target_group].path_patterns, [])) == 0
      error_message = "The default target group takes every unmatched request, so it can't have path_patterns."
    }
    precondition {
      condition     = !var.redirect_http || var.https_listener.port != 80
      error_message = "https_listener.port can't be 80 while redirect_http uses port 80."
    }
  }
}

# ---- Target groups ---------------------------------------------------------------------------

resource "aws_lb_target_group" "this" {
  #checkov:skip=CKV_AWS_378:TLS ends at the load balancer; traffic to targets stays in the VPC, and protocol = "HTTPS" is available per group.
  for_each = var.target_groups

  name                 = each.value.name
  vpc_id               = var.vpc_id
  port                 = each.value.port
  protocol             = each.value.protocol
  protocol_version     = "HTTP1"
  target_type          = each.value.target_type
  deregistration_delay = each.value.deregistration_delay

  health_check {
    enabled             = true
    protocol            = each.value.protocol
    port                = "traffic-port"
    path                = each.value.health_check.path
    matcher             = each.value.health_check.matcher
    interval            = each.value.health_check.interval
    timeout             = each.value.health_check.timeout
    healthy_threshold   = each.value.health_check.healthy_threshold
    unhealthy_threshold = each.value.health_check.unhealthy_threshold
  }

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })

  # A target group can't be replaced while a listener uses it; create the new one first.
  lifecycle {
    create_before_destroy = true
  }
}

# ---- Listeners -------------------------------------------------------------------------------

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.this.arn
  port              = var.https_listener.port
  protocol          = "HTTPS"
  ssl_policy        = var.https_listener.ssl_policy
  certificate_arn   = var.https_listener.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this[var.default_target_group].arn
  }

  tags = local.alb_tags
}

resource "aws_lb_listener_certificate" "additional" {
  for_each = toset(var.https_listener.additional_certificate_arns)

  listener_arn    = aws_lb_listener.https.arn
  certificate_arn = each.value
}

# Port 80 only redirects to HTTPS; it never forwards a request to a target.
resource "aws_lb_listener" "http_redirect" {
  count = var.redirect_http ? 1 : 0

  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"

    redirect {
      protocol    = "HTTPS"
      port        = tostring(var.https_listener.port)
      status_code = "HTTP_301"
    }
  }

  tags = local.alb_tags
}

resource "aws_lb_listener_rule" "path" {
  for_each = local.path_rules

  listener_arn = aws_lb_listener.https.arn
  priority     = each.value.priority

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this[each.key].arn
  }

  condition {
    path_pattern {
      values = each.value.path_patterns
    }
  }

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })
}

# ---- WAF -------------------------------------------------------------------------------------

resource "aws_wafv2_web_acl_association" "this" {
  count = var.web_acl_arn == null ? 0 : 1

  resource_arn = aws_lb.this.arn
  web_acl_arn  = var.web_acl_arn
}
