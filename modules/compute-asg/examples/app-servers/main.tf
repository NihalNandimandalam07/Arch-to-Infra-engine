# Example: asg_app of src/ir/examples/three_tier_web.json, drawn as "EC2 Auto Scaling t3.medium"
# with min 2 and max 4 servers running Amazon Linux 2023 in the app subnets, behind the load
# balancer's target group on 8080.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The IDs and ARNs in it stand in for outputs of network-vpc (app subnets),
# security-sg (sg_app), security-iam-role (role_app), security-kms (kms_data) and network-alb
# (the asg_app target group).

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0, < 7.0"
    }
  }
}

provider "aws" {
  region = "us-east-1"
}

locals {
  inputs = jsondecode(file("${path.module}/inputs.json"))
}

module "app_servers" {
  source = "../.."

  autoscaling_group     = local.inputs.autoscaling_group
  instance              = local.inputs.instance
  subnet_ids            = local.inputs.subnet_ids
  security_group_ids    = local.inputs.security_group_ids
  instance_profile_name = local.inputs.instance_profile_name
  kms_key_arn           = local.inputs.kms_key_arn
  target_group_arns     = local.inputs.target_group_arns
  tags                  = local.inputs.tags
}

output "autoscaling_group_name" {
  value = module.app_servers.autoscaling_group_name
}
