# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
  mock_resource "aws_lb" {
    defaults = {
      arn        = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/shop-dev-web-alb/0123456789abcdef"
      arn_suffix = "app/shop-dev-web-alb/0123456789abcdef"
    }
  }
  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-app-tg/0123456789abcdef"
    }
  }
  mock_resource "aws_lb_listener" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/shop-dev-web-alb/0123456789abcdef/0123456789abcdef"
    }
  }
}

# alb_web of src/ir/examples/three_tier_web.json, as the Assembly tool would pass it.
variables {
  load_balancer = {
    name               = "shop-dev-web-alb"
    scheme             = "internet-facing"
    subnet_ids         = ["subnet-0a1b2c3d4e5f60001", "subnet-0a1b2c3d4e5f60002"]
    security_group_ids = ["sg-0a1b2c3d4e5f60001"]
    ir_resource_id     = "alb_web"
  }

  vpc_id = "vpc-0a1b2c3d4e5f60001"

  https_listener = {
    certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555"
  }

  target_groups = {
    asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app", health_check = { path = "/health" } }
  }

  default_target_group = "asg_app"

  access_logs = { bucket = "shop-dev-logs-123456789012-us-east-1", prefix = "alb/web" }

  tags = {
    Application = "shop"
    Environment = "dev"
    Owner       = "platform-team"
    CostCenter  = "1234"
    ManagedBy   = "terraform"
    GeneratedBy = "arch-to-infra-engine"
    A2IJobId    = "job123"
  }
}

# ---- what gets built -----------------------------------------------------------------------

run "internet_facing_https_only" {
  command = plan

  assert {
    condition     = aws_lb.this.internal == false && aws_lb.this.load_balancer_type == "application"
    error_message = "An internet-facing Application Load Balancer."
  }
  assert {
    condition     = aws_lb.this.drop_invalid_header_fields && aws_lb.this.desync_mitigation_mode == "defensive" && aws_lb.this.enable_waf_fail_open == false
    error_message = "Request hardening must be on."
  }
  assert {
    condition     = aws_lb.this.enable_deletion_protection
    error_message = "Deletion protection is on by default."
  }
  assert {
    condition     = aws_lb.this.access_logs[0].enabled && aws_lb.this.access_logs[0].bucket == "shop-dev-logs-123456789012-us-east-1"
    error_message = "Access logs must be on."
  }
  assert {
    condition     = aws_lb_listener.https.protocol == "HTTPS" && aws_lb_listener.https.port == 443 && aws_lb_listener.https.ssl_policy == "ELBSecurityPolicy-TLS13-1-2-2021-06"
    error_message = "HTTPS on 443 with the TLS 1.3 policy."
  }
  assert {
    condition     = aws_lb_listener.https.default_action[0].type == "forward"
    error_message = "The HTTPS listener forwards to the default target group."
  }
  assert {
    condition = (
      length(aws_lb_listener.http_redirect) == 1 &&
      aws_lb_listener.http_redirect[0].default_action[0].type == "redirect" &&
      aws_lb_listener.http_redirect[0].default_action[0].redirect[0].protocol == "HTTPS" &&
      aws_lb_listener.http_redirect[0].default_action[0].redirect[0].port == "443" &&
      aws_lb_listener.http_redirect[0].default_action[0].redirect[0].status_code == "HTTP_301"
    )
    error_message = "Port 80 must only redirect to HTTPS."
  }
  assert {
    condition = (
      aws_lb_target_group.this["asg_app"].port == 8080 &&
      aws_lb_target_group.this["asg_app"].protocol == "HTTP" &&
      aws_lb_target_group.this["asg_app"].health_check[0].path == "/health" &&
      aws_lb_target_group.this["asg_app"].health_check[0].matcher == "200-399"
    )
    error_message = "Target group on 8080 with the given health check path and default codes."
  }
  assert {
    condition     = length(aws_lb_listener_rule.path) == 0 && length(aws_wafv2_web_acl_association.this) == 0
    error_message = "No path rules and no WAF unless asked for."
  }
  assert {
    condition = (
      aws_lb.this.tags["Name"] == "shop-dev-web-alb" &&
      aws_lb.this.tags["A2IResourceId"] == "alb_web" &&
      aws_lb.this.tags["CostCenter"] == "1234" &&
      aws_lb_target_group.this["asg_app"].tags["Name"] == "shop-dev-app-tg" &&
      aws_lb_target_group.this["asg_app"].tags["A2IResourceId"] == "asg_app"
    )
    error_message = "Every resource carries the mandatory tags plus its own Name and A2IResourceId."
  }
}

run "internal_with_path_rules_and_waf" {
  command = plan

  variables {
    load_balancer = {
      name                = "shop-dev-api-alb"
      scheme              = "internal"
      subnet_ids          = ["subnet-0a1b2c3d4e5f60003", "subnet-0a1b2c3d4e5f60004"]
      security_group_ids  = ["sg-0a1b2c3d4e5f60002"]
      ir_resource_id      = "alb_api"
      deletion_protection = false
    }
    https_listener = {
      certificate_arn             = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555"
      additional_certificate_arns = ["arn:aws:acm:us-east-1:123456789012:certificate/66666666-7777-8888-9999-000000000000"]
    }
    redirect_http = false
    target_groups = {
      asg_web = { name = "shop-dev-web-tg", port = 8080, ir_resource_id = "asg_web" }
      ec2_api = { name = "shop-dev-api-tg", port = 8443, protocol = "HTTPS", ir_resource_id = "ec2_api", path_patterns = ["/api/*"], priority = 10 }
    }
    default_target_group = "asg_web"
    web_acl_arn          = "arn:aws:wafv2:us-east-1:123456789012:regional/webacl/shop-dev/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition     = aws_lb.this.internal && aws_lb.this.enable_deletion_protection == false
    error_message = "Internal, with deletion protection switched off as asked."
  }
  assert {
    condition     = length(aws_lb_listener.http_redirect) == 0
    error_message = "No HTTP listener when redirect_http is false."
  }
  assert {
    condition     = keys(aws_lb_listener_rule.path) == ["ec2_api"] && aws_lb_listener_rule.path["ec2_api"].priority == 10
    error_message = "One path rule for the API target group."
  }
  assert {
    condition     = aws_lb_target_group.this["ec2_api"].protocol == "HTTPS" && aws_lb_target_group.this["ec2_api"].health_check[0].protocol == "HTTPS"
    error_message = "An HTTPS target group is health-checked over HTTPS."
  }
  assert {
    condition     = length(aws_lb_listener_certificate.additional) == 1 && length(aws_wafv2_web_acl_association.this) == 1
    error_message = "The extra certificate and the WAF web ACL are attached."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_name_outside_convention" {
  command = plan
  variables {
    load_balancer = { name = "Shop_Web_LB", scheme = "internet-facing", subnet_ids = ["subnet-0a1b2c3d4e5f60001", "subnet-0a1b2c3d4e5f60002"], security_group_ids = ["sg-0a1b2c3d4e5f60001"], ir_resource_id = "alb_web" }
  }
  expect_failures = [var.load_balancer]
}

run "rejects_reserved_internal_prefix" {
  command = plan
  variables {
    load_balancer = { name = "internal-dev-web-alb", scheme = "internal", subnet_ids = ["subnet-0a1b2c3d4e5f60001", "subnet-0a1b2c3d4e5f60002"], security_group_ids = ["sg-0a1b2c3d4e5f60001"], ir_resource_id = "alb_web" }
  }
  expect_failures = [var.load_balancer]
}

run "rejects_single_subnet" {
  command = plan
  variables {
    load_balancer = { name = "shop-dev-web-alb", scheme = "internet-facing", subnet_ids = ["subnet-0a1b2c3d4e5f60001"], security_group_ids = ["sg-0a1b2c3d4e5f60001"], ir_resource_id = "alb_web" }
  }
  expect_failures = [var.load_balancer]
}

run "rejects_old_tls_policy" {
  command = plan
  variables {
    https_listener = { certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555", ssl_policy = "ELBSecurityPolicy-2016-08" }
  }
  expect_failures = [var.https_listener]
}

run "rejects_certificate_that_is_not_acm" {
  command = plan
  variables {
    https_listener = { certificate_arn = "arn:aws:iam::123456789012:server-certificate/web" }
  }
  expect_failures = [var.https_listener]
}

run "rejects_long_target_group_name" {
  command = plan
  variables {
    target_groups = {
      asg_app = { name = "shop-dev-application-server-pool-tg", port = 8080, ir_resource_id = "asg_app" }
    }
  }
  expect_failures = [var.target_groups]
}

run "rejects_health_check_timeout_not_below_interval" {
  command = plan
  variables {
    target_groups = {
      asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app", health_check = { interval = 10, timeout = 10 } }
    }
  }
  expect_failures = [var.target_groups]
}

run "rejects_path_rule_without_priority" {
  command = plan
  variables {
    target_groups = {
      asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app" }
      ec2_api = { name = "shop-dev-api-tg", port = 8080, ir_resource_id = "ec2_api", path_patterns = ["/api/*"] }
    }
  }
  expect_failures = [var.target_groups]
}

run "rejects_duplicate_priorities" {
  command = plan
  variables {
    target_groups = {
      asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app" }
      ec2_api = { name = "shop-dev-api-tg", port = 8080, ir_resource_id = "ec2_api", path_patterns = ["/api/*"], priority = 10 }
      ec2_adm = { name = "shop-dev-adm-tg", port = 8080, ir_resource_id = "ec2_adm", path_patterns = ["/admin/*"], priority = 10 }
    }
  }
  expect_failures = [var.target_groups]
}

run "rejects_unknown_default_target_group" {
  command = plan
  variables {
    default_target_group = "asg_missing"
  }
  expect_failures = [aws_lb.this]
}

run "rejects_default_target_group_with_path_rule" {
  command = plan
  variables {
    target_groups = {
      asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app", path_patterns = ["/app/*"], priority = 5 }
    }
  }
  expect_failures = [aws_lb.this]
}

run "rejects_https_on_port_80_with_redirect" {
  command = plan
  variables {
    https_listener = { certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555", port = 80 }
  }
  expect_failures = [aws_lb.this]
}

run "rejects_bad_log_prefix" {
  command = plan
  variables {
    access_logs = { bucket = "shop-dev-logs-123456789012-us-east-1", prefix = "/AWSLogs/" }
  }
  expect_failures = [var.access_logs]
}

run "rejects_reserved_tags" {
  command = plan
  variables {
    tags = {
      Application = "shop"
      Environment = "dev"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
      Name        = "override"
    }
  }
  expect_failures = [var.tags]
}
