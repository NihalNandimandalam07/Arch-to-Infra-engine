# Example: the role the Requirements agent infers for the app servers (asg_app) of
# src/ir/examples/three_tier_web.json. The link asg_app -> s3_assets becomes read_write access to
# the assets bucket; the bucket is encrypted with kms_data, so the role may use that key through
# S3 only. The app writes its logs to /shop/dev/app.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The ARNs in it stand in for outputs of storage-s3, security-kms and
# obs-cloudwatch.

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

module "app_role" {
  source = "../.."

  role   = local.inputs.role
  access = local.inputs.access
  tags   = local.inputs.tags
}

output "instance_profile_name" {
  value = module.app_role.instance_profile_name
}
