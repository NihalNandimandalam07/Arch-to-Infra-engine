# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {}

# One log group and one alarm of each target type.
variables {
  log_groups = {
    log_app = { name = "/shop/dev/app", ir_resource_id = "log_app", retention_days = 90 }
  }
  kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"

  alarms = {
    alarm_app_cpu = {
      name           = "shop-dev-app-cpu-alarm"
      ir_resource_id = "alarm_app_cpu"
      description    = "App servers are busy."
      target         = { type = "autoscaling_group", id = "shop-dev-app-asg" }
      metric         = "CPUUtilization"
      threshold      = 80
    }
    alarm_bastion_status = {
      name           = "shop-dev-bastion-status-alarm"
      ir_resource_id = "alarm_bastion_status"
      description    = "The jump host failed a status check."
      target         = { type = "ec2_instance", id = "i-0123456789abcdef0" }
      metric         = "StatusCheckFailed"
      threshold      = 0
      period         = 60
    }
    alarm_db_storage = {
      name               = "shop-dev-db-storage-alarm"
      ir_resource_id     = "alarm_db_storage"
      description        = "The database is running out of storage."
      target             = { type = "rds_instance", id = "shop-dev-main-rds" }
      metric             = "FreeStorageSpace"
      threshold          = 2147483648
      evaluation_periods = 1
    }
    alarm_web_5xx = {
      name           = "shop-dev-web-5xx-alarm"
      ir_resource_id = "alarm_web_5xx"
      description    = "The load balancer is returning server errors."
      target         = { type = "alb", id = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/shop-dev-web-alb/0123456789abcdef" }
      metric         = "HTTPCode_ELB_5XX_Count"
      threshold      = 10
    }
    alarm_app_unhealthy = {
      name           = "shop-dev-app-unhealthy-alarm"
      ir_resource_id = "alarm_app_unhealthy"
      description    = "No healthy app servers."
      target = {
        type              = "target_group"
        id                = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-app-tg/0123456789abcdef"
        load_balancer_arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/shop-dev-web-alb/0123456789abcdef"
      }
      metric             = "HealthyHostCount"
      threshold          = 1
      period             = 60
      evaluation_periods = 2
    }
  }
  alarm_topic_arns = ["arn:aws:sns:us-east-1:123456789012:shop-dev-alerts"]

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

run "log_group" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_log_group.this["log_app"].name == "/shop/dev/app" &&
      aws_cloudwatch_log_group.this["log_app"].retention_in_days == 90 &&
      aws_cloudwatch_log_group.this["log_app"].kms_key_id == var.kms_key_arn &&
      aws_cloudwatch_log_group.this["log_app"].log_group_class == "STANDARD"
    )
    error_message = "The log group is encrypted with the workload key, standard class, with its retention."
  }
  assert {
    condition     = aws_cloudwatch_log_group.this["log_app"].deletion_protection_enabled == true
    error_message = "Deletion protection is on by default."
  }
  assert {
    condition = (
      aws_cloudwatch_log_group.this["log_app"].tags["Name"] == "/shop/dev/app" &&
      aws_cloudwatch_log_group.this["log_app"].tags["A2IResourceId"] == "log_app" &&
      aws_cloudwatch_log_group.this["log_app"].tags["CostCenter"] == "1234"
    )
    error_message = "The log group is named and tagged."
  }
}

run "alarm_defaults_come_from_the_metric" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].namespace == "AWS/EC2" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].dimensions["AutoScalingGroupName"] == "shop-dev-app-asg" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].statistic == "Average" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].comparison_operator == "GreaterThanThreshold" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].period == 300 &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].evaluation_periods == 3 &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].datapoints_to_alarm == 3 &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].treat_missing_data == "missing"
    )
    error_message = "ASG CPU: AWS/EC2 by group name, average above the threshold for 3 of 3 five-minute periods."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_bastion_status"].dimensions["InstanceId"] == "i-0123456789abcdef0" &&
      aws_cloudwatch_metric_alarm.this["alarm_bastion_status"].statistic == "Maximum"
    )
    error_message = "Status checks use the instance ID and the maximum."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_db_storage"].namespace == "AWS/RDS" &&
      aws_cloudwatch_metric_alarm.this["alarm_db_storage"].dimensions["DBInstanceIdentifier"] == "shop-dev-main-rds" &&
      aws_cloudwatch_metric_alarm.this["alarm_db_storage"].statistic == "Minimum" &&
      aws_cloudwatch_metric_alarm.this["alarm_db_storage"].comparison_operator == "LessThanThreshold"
    )
    error_message = "Free storage alarms when it is low."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_web_5xx"].namespace == "AWS/ApplicationELB" &&
      aws_cloudwatch_metric_alarm.this["alarm_web_5xx"].dimensions["LoadBalancer"] == "app/shop-dev-web-alb/0123456789abcdef" &&
      aws_cloudwatch_metric_alarm.this["alarm_web_5xx"].statistic == "Sum" &&
      aws_cloudwatch_metric_alarm.this["alarm_web_5xx"].treat_missing_data == "notBreaching"
    )
    error_message = "Load balancer errors use the ARN suffix, the sum, and no data means no errors."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_app_unhealthy"].dimensions["TargetGroup"] == "targetgroup/shop-dev-app-tg/0123456789abcdef" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_unhealthy"].dimensions["LoadBalancer"] == "app/shop-dev-web-alb/0123456789abcdef" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_unhealthy"].comparison_operator == "LessThanThreshold" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_unhealthy"].treat_missing_data == "breaching" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_unhealthy"].datapoints_to_alarm == 2
    )
    error_message = "Healthy hosts: per target group and load balancer, low is bad, and no data is an outage."
  }
}

run "alarms_notify_the_topic" {
  command = plan

  assert {
    condition = alltrue([
      for a in aws_cloudwatch_metric_alarm.this :
      a.actions_enabled && a.alarm_actions == toset(var.alarm_topic_arns) && a.ok_actions == toset(var.alarm_topic_arns)
    ])
    error_message = "Every alarm notifies the topic when it fires and when it clears."
  }
  assert {
    condition = alltrue([
      for k, a in aws_cloudwatch_metric_alarm.this : a.tags["A2IResourceId"] == k && a.tags["Name"] == a.alarm_name
    ])
    error_message = "Alarms are named and tagged."
  }
}

run "overrides_and_no_ok_notification" {
  command = plan

  variables {
    log_groups = {}
    alarms = {
      alarm_app_cpu = {
        name                = "shop-dev-app-cpu-alarm"
        ir_resource_id      = "alarm_app_cpu"
        description         = "App servers are busy."
        target              = { type = "autoscaling_group", id = "shop-dev-app-asg" }
        metric              = "CPUUtilization"
        threshold           = 90
        statistic           = "Maximum"
        comparison          = "GreaterThanOrEqualToThreshold"
        evaluation_periods  = 5
        datapoints_to_alarm = 3
        treat_missing_data  = "breaching"
      }
    }
    notify_on_ok = false
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].statistic == "Maximum" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].comparison_operator == "GreaterThanOrEqualToThreshold" &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].datapoints_to_alarm == 3 &&
      aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].treat_missing_data == "breaching"
    )
    error_message = "Explicit settings override the metric defaults."
  }
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.this["alarm_app_cpu"].ok_actions) == 0
    error_message = "notify_on_ok = false sends no OK notifications."
  }
  assert {
    condition     = length(aws_cloudwatch_log_group.this) == 0
    error_message = "Alarms alone need no key and make no log groups."
  }
}

run "example_plans" {
  command = plan

  module {
    source = "./examples/three-tier"
  }

  assert {
    condition     = length(output.alarm_names) == 4
    error_message = "The three-tier example plans its four alarms."
  }
}

# ---- what is refused -------------------------------------------------------------------------
# Each run breaks exactly one rule.

run "rejects_a_log_group_name_outside_the_convention" {
  command = plan
  variables {
    log_groups = { log_app = { name = "/shop-app-logs", ir_resource_id = "log_app" } }
  }
  expect_failures = [var.log_groups]
}

run "rejects_a_retention_cloudwatch_does_not_offer" {
  command = plan
  variables {
    log_groups = { log_app = { name = "/shop/dev/app", ir_resource_id = "log_app", retention_days = 100 } }
  }
  expect_failures = [var.log_groups]
}

run "rejects_a_log_group_the_workload_key_does_not_cover" {
  command = plan
  variables {
    log_groups = { log_app = { name = "/other/dev/app", ir_resource_id = "log_app" } }
  }
  expect_failures = [aws_cloudwatch_log_group.this]
}

run "rejects_log_groups_without_a_key" {
  command = plan
  variables {
    kms_key_arn = null
  }
  expect_failures = [aws_cloudwatch_log_group.this]
}

run "rejects_unprotected_log_groups_in_prod" {
  command = plan
  variables {
    log_groups = { log_app = { name = "/shop/prod/app", ir_resource_id = "log_app", deletion_protection = false } }
    alarms     = {}
    tags = {
      Application = "shop"
      Environment = "prod"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
    }
  }
  expect_failures = [aws_cloudwatch_log_group.this]
}

run "rejects_a_metric_the_target_does_not_have" {
  command = plan
  variables {
    alarms = {
      alarm_db = {
        name           = "shop-dev-db-alarm"
        ir_resource_id = "alarm_db"
        description    = "Wrong metric for a database."
        target         = { type = "rds_instance", id = "shop-dev-main-rds" }
        metric         = "HealthyHostCount"
        threshold      = 1
      }
    }
  }
  expect_failures = [var.alarms]
}

run "rejects_a_target_id_of_the_wrong_kind" {
  command = plan
  variables {
    alarms = {
      alarm_app_cpu = {
        name           = "shop-dev-app-cpu-alarm"
        ir_resource_id = "alarm_app_cpu"
        description    = "An instance ID given for a group."
        target         = { type = "autoscaling_group", id = "i-0123456789abcdef0" }
        metric         = "CPUUtilization"
        threshold      = 80
      }
    }
  }
  expect_failures = [var.alarms]
}

run "rejects_a_target_group_alarm_without_its_load_balancer" {
  command = plan
  variables {
    alarms = {
      alarm_app_unhealthy = {
        name           = "shop-dev-app-unhealthy-alarm"
        ir_resource_id = "alarm_app_unhealthy"
        description    = "No load balancer given."
        target         = { type = "target_group", id = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-app-tg/0123456789abcdef" }
        metric         = "HealthyHostCount"
        threshold      = 1
      }
    }
  }
  expect_failures = [var.alarms]
}

run "rejects_an_evaluation_longer_than_a_day" {
  command = plan
  variables {
    alarms = {
      alarm_app_cpu = {
        name               = "shop-dev-app-cpu-alarm"
        ir_resource_id     = "alarm_app_cpu"
        description        = "Watches two days."
        target             = { type = "autoscaling_group", id = "shop-dev-app-asg" }
        metric             = "CPUUtilization"
        threshold          = 80
        period             = 3600
        evaluation_periods = 48
      }
    }
  }
  expect_failures = [var.alarms]
}

run "rejects_an_alarm_without_a_description" {
  command = plan
  variables {
    alarms = {
      alarm_app_cpu = {
        name           = "shop-dev-app-cpu-alarm"
        ir_resource_id = "alarm_app_cpu"
        description    = " "
        target         = { type = "autoscaling_group", id = "shop-dev-app-asg" }
        metric         = "CPUUtilization"
        threshold      = 80
      }
    }
  }
  expect_failures = [var.alarms]
}

run "rejects_a_topic_that_is_not_sns" {
  command = plan
  variables {
    alarm_topic_arns = ["arn:aws:sqs:us-east-1:123456789012:shop-dev-alerts"]
  }
  expect_failures = [var.alarm_topic_arns]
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
      Name        = "mine"
    }
  }
  expect_failures = [var.tags]
}
