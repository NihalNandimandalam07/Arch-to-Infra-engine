# Example: the security groups of src/ir/examples/three_tier_web.json, inferred from its links:
#   users -> alb_web : https/443        sg_alb allows 443 (and 80, to redirect) from the internet
#   alb_web -> asg_app : http/8080      sg_alb may send 8080 to sg_app; sg_app accepts it
#   asg_app -> rds_main : postgres/5432 sg_app may send 5432 to sg_db; sg_db accepts it
#   asg_app -> s3_assets : https        sg_app may send 443 out (through NAT)
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The VPC ID stands in for the network-vpc output.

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

module "security_groups" {
  source = "../.."

  vpc_id          = local.inputs.vpc_id
  security_groups = local.inputs.security_groups
  tags            = local.inputs.tags
}

output "security_group_ids" {
  value = module.security_groups.security_group_ids
}
