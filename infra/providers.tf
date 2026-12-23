provider "aws" {
  region              = var.region
  allowed_account_ids = var.allowed_account_ids

  default_tags {
    tags = merge(var.tags, {
      Project   = "arch-to-infra-engine"
      Component = "engine"
      ManagedBy = "terraform"
    })
  }

  # The organisation's tagging automation adds these to some resources after creation (first
  # seen on the Bedrock Knowledge Base, 2026-12-23). They're governance tags we don't own, so
  # Terraform leaves them alone instead of removing them on every apply.
  ignore_tags {
    keys = ["CreatedBy", "CreatedDate", "PrincipalId"]
  }
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}
