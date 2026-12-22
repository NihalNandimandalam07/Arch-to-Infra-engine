# Example: the assets bucket of src/ir/examples/three_tier_web.json (s3_assets, purpose
# static_assets): encrypted with the workload's data key, versioned, old versions kept 90 days,
# and its access logs sent to the log bucket (examples/log-bucket).
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The key ARN stands in for the security-kms output. The name ends in a
# sample account ID, so a real plan needs the Assembly tool's name for your account.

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

module "assets" {
  source = "../.."

  bucket         = local.inputs.bucket
  kms_key_arn    = local.inputs.kms_key_arn
  access_logging = local.inputs.access_logging
  retention      = local.inputs.retention
  tags           = local.inputs.tags
}

output "bucket_arn" {
  value = module.assets.bucket_arn
}
