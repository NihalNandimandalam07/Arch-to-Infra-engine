# Example: the log bucket the Requirements agent infers for src/ir/examples/three_tier_web.json.
# The load balancer writes its access logs under alb/web/, and the assets bucket its S3 server
# access logs under s3/. AWS requires SSE-S3 for these, so the bucket has no KMS key. Logs are
# deleted after a year.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The name ends in a sample account ID, so a real plan needs the Assembly
# tool's name for your account.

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

module "logs" {
  source = "../.."

  bucket       = local.inputs.bucket
  log_delivery = local.inputs.log_delivery
  retention    = local.inputs.retention
  tags         = local.inputs.tags
}

output "bucket_name" {
  value = module.logs.bucket_name
}
