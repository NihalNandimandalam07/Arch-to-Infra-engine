# Example: rds_main of src/ir/examples/three_tier_web.json, drawn as "Amazon RDS PostgreSQL" with
# multi_az = true. The diagram gives no version or size, so the Requirements agent picks
# PostgreSQL 16 on db.t4g.medium with 20 GB that may grow to 100 GB.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The IDs and ARNs in it stand in for outputs of network-vpc (data subnets),
# security-sg (sg_db), security-kms (kms_data, kms_logs) and security-iam-role (the monitoring
# role).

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

module "database" {
  source = "../.."

  database            = local.inputs.database
  subnet_ids          = local.inputs.subnet_ids
  security_group_ids  = local.inputs.security_group_ids
  kms_key_arn         = local.inputs.kms_key_arn
  monitoring_role_arn = local.inputs.monitoring_role_arn
  logs                = local.inputs.logs
  tags                = local.inputs.tags
}

output "endpoint_address" {
  value = module.database.endpoint_address
}
