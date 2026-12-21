# Example: the network of a three-tier web app over two AZs (src/ir/examples/three_tier_web.json).
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The KMS key here stands in for the security-kms module.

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

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

# A key CloudWatch Logs may use for log groups in this account and region.
data "aws_iam_policy_document" "logs_key" {
  #checkov:skip=CKV_AWS_109:Key policies must name the key as "*" (it means "this key").
  #checkov:skip=CKV_AWS_111:Key policies must name the key as "*" (it means "this key").
  #checkov:skip=CKV_AWS_356:Key policies must name the key as "*" (it means "this key").
  statement {
    sid       = "AccountAdministers"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }

  statement {
    sid       = "CloudWatchLogsUse"
    actions   = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${data.aws_region.current.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:aws:logs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:log-group:*"]
    }
  }
}

resource "aws_kms_key" "logs" {
  description         = "Example key for network-vpc flow logs"
  enable_key_rotation = true
  policy              = data.aws_iam_policy_document.logs_key.json
}

module "network" {
  source = "../.."

  vpc              = local.inputs.vpc
  internet_gateway = local.inputs.internet_gateway
  subnets          = local.inputs.subnets
  nat_gateways     = local.inputs.nat_gateways
  route_tables     = local.inputs.route_tables
  flow_logs        = merge(local.inputs.flow_logs, { kms_key_arn = aws_kms_key.logs.arn })
  tags             = local.inputs.tags
}

output "subnet_ids_by_tier" {
  value = module.network.subnet_ids_by_tier
}
