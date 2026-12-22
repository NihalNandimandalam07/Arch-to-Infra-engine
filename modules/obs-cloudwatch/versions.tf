terraform {
  # 1.10: the same baseline as network-vpc, so generated root modules pin one version.
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.25: the first release with deletion_protection_enabled on log groups.
      version = ">= 6.25, < 7.0"
    }
  }
}
