# Example: the load balancer of a three-tier web app (alb_web in src/ir/examples/three_tier_web.json):
# HTTPS on 443 for internet users, port 80 redirected to HTTPS, and requests forwarded to the app
# Auto Scaling group on 8080 (the link alb_web -> asg_app).
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The IDs in it stand in for outputs of other modules: subnets and VPC from
# network-vpc, the security group from security-sg, the log bucket from storage-s3, and an ACM
# certificate for the site's domain.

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

module "alb" {
  source = "../.."

  load_balancer        = local.inputs.load_balancer
  vpc_id               = local.inputs.vpc_id
  https_listener       = local.inputs.https_listener
  redirect_http        = local.inputs.redirect_http
  target_groups        = local.inputs.target_groups
  default_target_group = local.inputs.default_target_group
  access_logs          = local.inputs.access_logs
  tags                 = local.inputs.tags
}

output "alb_dns_name" {
  value = module.alb.alb_dns_name
}

output "target_group_arns" {
  value = module.alb.target_group_arns
}
