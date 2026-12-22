# obs-cloudwatch: a workload's own log groups (encrypted, with a retention) and its CloudWatch
# alarms, built from a catalogue of known metrics per target type. See README.md.

locals {
  # What each alarm target's id must look like (the outputs of the module that built it).
  target_id_patterns = {
    autoscaling_group = "^[a-z0-9]+(-[a-z0-9]+)*-asg$"
    ec2_instance      = "^i-[0-9a-f]{8,17}$"
    rds_instance      = "^[a-z][a-z0-9]*(-[a-z0-9]+)*-rds$"
    alb               = "^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:loadbalancer/app/.+$"
    target_group      = "^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:targetgroup/.+$"
  }

  namespaces = {
    autoscaling_group = "AWS/EC2"
    ec2_instance      = "AWS/EC2"
    rds_instance      = "AWS/RDS"
    alb               = "AWS/ApplicationELB"
    target_group      = "AWS/ApplicationELB"
  }

  # The metrics the module knows, per target type, with the defaults that suit each: the
  # statistic, whether a high ("high") or low ("low") value is bad, and how missing data counts.
  # Counts that are only reported when something happens (errors) treat no data as "fine".
  ec2_metrics = {
    CPUUtilization                = { statistic = "Average", bad = "high", missing = "missing" }
    CPUCreditBalance              = { statistic = "Minimum", bad = "low", missing = "missing" }
    StatusCheckFailed             = { statistic = "Maximum", bad = "high", missing = "missing" }
    StatusCheckFailed_Instance    = { statistic = "Maximum", bad = "high", missing = "missing" }
    StatusCheckFailed_System      = { statistic = "Maximum", bad = "high", missing = "missing" }
    StatusCheckFailed_AttachedEBS = { statistic = "Maximum", bad = "high", missing = "missing" }
    NetworkIn                     = { statistic = "Average", bad = "high", missing = "missing" }
    NetworkOut                    = { statistic = "Average", bad = "high", missing = "missing" }
  }
  metrics = {
    autoscaling_group = local.ec2_metrics
    ec2_instance      = local.ec2_metrics
    rds_instance = {
      CPUUtilization      = { statistic = "Average", bad = "high", missing = "missing" }
      FreeStorageSpace    = { statistic = "Minimum", bad = "low", missing = "missing" }
      FreeableMemory      = { statistic = "Minimum", bad = "low", missing = "missing" }
      DatabaseConnections = { statistic = "Maximum", bad = "high", missing = "missing" }
      ReadLatency         = { statistic = "Average", bad = "high", missing = "missing" }
      WriteLatency        = { statistic = "Average", bad = "high", missing = "missing" }
      DiskQueueDepth      = { statistic = "Average", bad = "high", missing = "missing" }
      SwapUsage           = { statistic = "Maximum", bad = "high", missing = "missing" }
      BurstBalance        = { statistic = "Minimum", bad = "low", missing = "missing" }
      ReplicaLag          = { statistic = "Maximum", bad = "high", missing = "missing" }
    }
    alb = {
      HTTPCode_ELB_5XX_Count         = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      HTTPCode_Target_5XX_Count      = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      RejectedConnectionCount        = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      TargetConnectionErrorCount     = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      ClientTLSNegotiationErrorCount = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      TargetResponseTime             = { statistic = "Average", bad = "high", missing = "notBreaching" }
      RequestCount                   = { statistic = "Sum", bad = "high", missing = "notBreaching" }
    }
    target_group = {
      # No data for HealthyHostCount means the load balancer sees no targets at all: an outage.
      HealthyHostCount          = { statistic = "Minimum", bad = "low", missing = "breaching" }
      UnHealthyHostCount        = { statistic = "Maximum", bad = "high", missing = "missing" }
      HTTPCode_Target_5XX_Count = { statistic = "Sum", bad = "high", missing = "notBreaching" }
      TargetResponseTime        = { statistic = "Average", bad = "high", missing = "notBreaching" }
      RequestCountPerTarget     = { statistic = "Sum", bad = "high", missing = "notBreaching" }
    }
  }

  alarms = {
    for k, a in var.alarms : k => merge(a, {
      namespace = local.namespaces[a.target.type]
      known     = local.metrics[a.target.type][a.metric]
      dimensions = {
        autoscaling_group = { AutoScalingGroupName = a.target.id }
        ec2_instance      = { InstanceId = a.target.id }
        rds_instance      = { DBInstanceIdentifier = a.target.id }
        # Load balancer metrics are keyed by the end of the ARN (app/<name>/<id>).
        alb = { LoadBalancer = try(regex("loadbalancer/(app/.+)$", a.target.id)[0], "") }
        target_group = {
          TargetGroup  = try(regex(":(targetgroup/.+)$", a.target.id)[0], "")
          LoadBalancer = try(regex("loadbalancer/(app/.+)$", a.target.load_balancer_arn)[0], "")
        }
      }[a.target.type]
    })
  }
}

resource "aws_cloudwatch_log_group" "this" {
  for_each = var.log_groups

  name              = each.value.name
  retention_in_days = each.value.retention_days
  kms_key_id        = var.kms_key_arn
  log_group_class   = "STANDARD" # Infrequent Access can't feed metric filters or Live Tail.

  deletion_protection_enabled = each.value.deletion_protection
  skip_destroy                = false

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })

  lifecycle {
    precondition {
      condition     = var.kms_key_arn != null
      error_message = "kms_key_arn is required when log_groups is not empty: log groups are always encrypted with the workload key."
    }
    precondition {
      # security-kms lets CloudWatch Logs use the key only for /{Application}/{Environment}/*.
      condition     = startswith(each.value.name, "/${lookup(var.tags, "Application", "")}/${lookup(var.tags, "Environment", "")}/")
      error_message = "Log group ${each.value.name} must start with /{Application}/{Environment}/ from the tags; the workload key only covers those log groups."
    }
    precondition {
      # DESIGN.md D11: production data is protected from deletion.
      condition     = lookup(var.tags, "Environment", "") != "prod" || each.value.deletion_protection
      error_message = "In prod, deletion_protection must stay on for log group ${each.value.name}."
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each = local.alarms

  alarm_name        = each.value.name
  alarm_description = each.value.description

  namespace   = each.value.namespace
  metric_name = each.value.metric
  dimensions  = each.value.dimensions
  statistic   = coalesce(each.value.statistic, each.value.known.statistic)

  comparison_operator = coalesce(
    each.value.comparison,
    each.value.known.bad == "high" ? "GreaterThanThreshold" : "LessThanThreshold"
  )
  threshold           = each.value.threshold
  period              = each.value.period
  evaluation_periods  = each.value.evaluation_periods
  datapoints_to_alarm = coalesce(each.value.datapoints_to_alarm, each.value.evaluation_periods)
  treat_missing_data  = coalesce(each.value.treat_missing_data, each.value.known.missing)

  actions_enabled = true
  alarm_actions   = var.alarm_topic_arns
  ok_actions      = var.notify_on_ok ? var.alarm_topic_arns : []

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })
}
