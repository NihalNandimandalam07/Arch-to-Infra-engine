# Example: logs and alarms for the three-tier sample (src/ir/examples/three_tier_web.json). The
# Requirements agent infers these items (origin "inferred", with a rationale): a log group for the
# app servers' CloudWatch agent, and alarms on the things that page someone - app CPU, no healthy
# servers behind the load balancer, load balancer 5xx errors and low database storage.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The names and ARNs in it stand in for outputs of compute-asg (asg_app),
# network-alb (alb_web and its tg), data-rds (rds_main) and security-kms (kms_data). The SNS topic
# stands for the workload's alert topic.

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.25, < 7.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

locals {
  inputs = jsondecode(file("${path.module}/inputs.json"))
}

module "observability" {
  source = "../.."

  log_groups       = local.inputs.log_groups
  kms_key_arn      = local.inputs.kms_key_arn
  alarms           = local.inputs.alarms
  alarm_topic_arns = local.inputs.alarm_topic_arns
  tags             = local.inputs.tags
}

output "alarm_names" {
  value = module.observability.alarm_names
}
