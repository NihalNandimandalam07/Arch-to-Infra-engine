# Example: the keys the Requirements agent infers for src/ir/examples/three_tier_web.json:
#   kms_data  the database, the assets bucket and the app servers' EBS volumes (launched by Auto
#             Scaling, so its service-linked role gets access)
#   kms_logs  the log groups, including VPC flow logs (CloudWatch Logs gets access)
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json.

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

module "keys" {
  source = "../.."

  keys = local.inputs.keys
  tags = local.inputs.tags
}

output "key_arns" {
  value = module.keys.key_arns
}
