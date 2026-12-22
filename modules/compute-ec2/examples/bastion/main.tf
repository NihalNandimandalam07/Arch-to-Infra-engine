# Example: a jump host (ec2_bastion, role "bastion") for reaching private resources such as the
# database. It is private like everything else: engineers connect through Session Manager (port
# forwarding to the database, for example), so it needs no public IP, SSH key or open port 22.
# Its security group (sg_bastion) has no ingress, and the database group accepts 5432 from it.
#
# The inputs are in inputs.json, the same shape the Assembly tool produces; tests check that file
# against module.json. The IDs and ARNs in it stand in for outputs of network-vpc (an app subnet),
# security-sg, security-iam-role (role_bastion, with ssm_access) and security-kms (kms_data).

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

module "bastion" {
  source = "../.."

  instance              = local.inputs.instance
  subnet_ids            = local.inputs.subnet_ids
  security_group_ids    = local.inputs.security_group_ids
  instance_profile_name = local.inputs.instance_profile_name
  kms_key_arn           = local.inputs.kms_key_arn
  tags                  = local.inputs.tags
}

output "instance_ids" {
  value = module.bastion.instance_ids
}
