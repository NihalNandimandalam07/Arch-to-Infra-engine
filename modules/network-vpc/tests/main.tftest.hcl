# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:/shop/dev/main-vpc-flow" }
  }
}

# The network part of src/ir/examples/three_tier_web.json, spread over two AZs, as the Assembly
# tool would pass it.
variables {
  vpc = { name = "shop-dev-main-vpc", cidr = "10.0.0.0/16", ir_resource_id = "vpc_main" }

  internet_gateway = { name = "shop-dev-igw", ir_resource_id = "igw" }

  subnets = {
    subnet_public_a = { name = "shop-dev-public-a-snet", cidr = "10.0.0.0/24", availability_zone = "us-east-1a", tier = "public", route_table = "public", ir_resource_id = "subnet_public_a" }
    subnet_public_b = { name = "shop-dev-public-b-snet", cidr = "10.0.1.0/24", availability_zone = "us-east-1b", tier = "public", route_table = "public", ir_resource_id = "subnet_public_b" }
    subnet_app_a    = { name = "shop-dev-app-a-snet", cidr = "10.0.10.0/24", availability_zone = "us-east-1a", tier = "private_app", route_table = "app_a", ir_resource_id = "subnet_app_a" }
    subnet_app_b    = { name = "shop-dev-app-b-snet", cidr = "10.0.11.0/24", availability_zone = "us-east-1b", tier = "private_app", route_table = "app_b", ir_resource_id = "subnet_app_b" }
    subnet_data_a   = { name = "shop-dev-data-a-snet", cidr = "10.0.20.0/24", availability_zone = "us-east-1a", tier = "private_data", route_table = "data", ir_resource_id = "subnet_data_a" }
    subnet_data_b   = { name = "shop-dev-data-b-snet", cidr = "10.0.21.0/24", availability_zone = "us-east-1b", tier = "private_data", route_table = "data", ir_resource_id = "subnet_data_b" }
  }

  nat_gateways = {
    nat_a = { name = "shop-dev-a-nat", subnet = "subnet_public_a", ir_resource_id = "nat_a" }
    nat_b = { name = "shop-dev-b-nat", subnet = "subnet_public_b", ir_resource_id = "nat_b" }
  }

  route_tables = {
    public = { name = "shop-dev-public-rt" }
    app_a  = { name = "shop-dev-app-a-rt", nat_gateway = "nat_a" }
    app_b  = { name = "shop-dev-app-b-rt", nat_gateway = "nat_b" }
    data   = { name = "shop-dev-data-rt" }
  }

  flow_logs = {
    log_group_name = "/shop/dev/main-vpc-flow"
    role_name      = "shop-dev-main-vpc-flow-role"
    kms_key_arn    = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  }

  tags = {
    Application = "shop"
    Environment = "dev"
    Owner       = "platform-team"
    CostCenter  = "1234"
    ManagedBy   = "terraform"
    GeneratedBy = "arch-to-infra-engine"
    A2IJobId    = "job123"
  }
}

# ---- what gets built -----------------------------------------------------------------------

run "three_tier_network" {
  command = plan

  assert {
    condition     = length(aws_subnet.this) == 6 && length(aws_nat_gateway.this) == 2 && length(aws_route_table.this) == 4
    error_message = "Expected 6 subnets, 2 NAT gateways and 4 route tables."
  }
  assert {
    condition     = keys(aws_route.internet) == ["public"]
    error_message = "Only the public route table may route to the internet gateway."
  }
  assert {
    condition     = toset(keys(aws_route.nat)) == toset(["app_a", "app_b"])
    error_message = "The app route tables (and not the data one) route through NAT."
  }
  assert {
    condition     = alltrue([for s in aws_subnet.this : s.map_public_ip_on_launch == false])
    error_message = "No subnet may assign public IPs automatically."
  }
  assert {
    condition     = aws_vpc.this.enable_dns_hostnames && aws_vpc.this.enable_dns_support
    error_message = "DNS support and hostnames must be on."
  }
  assert {
    condition     = length(aws_default_security_group.this.ingress) == 0 && length(aws_default_security_group.this.egress) == 0
    error_message = "The default security group must have no rules."
  }
  assert {
    condition     = aws_default_security_group.this.tags["Name"] == "shop-dev-main-default-sg"
    error_message = "Default security group name."
  }
  assert {
    condition     = aws_cloudwatch_log_group.flow_logs.retention_in_days == 365 && aws_flow_log.this.traffic_type == "ALL"
    error_message = "Flow logs: all traffic, kept 365 days by default."
  }
  assert {
    condition     = aws_cloudwatch_log_group.flow_logs.kms_key_id == var.flow_logs.kms_key_arn
    error_message = "The flow log group must be encrypted with the given key."
  }
  assert {
    condition = (
      aws_subnet.this["subnet_app_a"].tags["Name"] == "shop-dev-app-a-snet" &&
      aws_subnet.this["subnet_app_a"].tags["A2IResourceId"] == "subnet_app_a" &&
      aws_subnet.this["subnet_app_a"].tags["CostCenter"] == "1234" &&
      aws_nat_gateway.this["nat_b"].tags["A2IResourceId"] == "nat_b" &&
      aws_vpc.this.tags["Name"] == "shop-dev-main-vpc"
    )
    error_message = "Every resource carries the mandatory tags plus its own Name and A2IResourceId."
  }
}

run "private_only_network" {
  command = plan

  variables {
    internet_gateway = null
    nat_gateways     = {}
    subnets = {
      subnet_data_a = { name = "shop-dev-data-a-snet", cidr = "10.0.20.0/24", availability_zone = "us-east-1a", tier = "private_data", route_table = "data", ir_resource_id = "subnet_data_a" }
    }
    route_tables = { data = { name = "shop-dev-data-rt" } }
  }

  assert {
    condition     = length(aws_internet_gateway.this) == 0 && length(aws_route.internet) == 0 && length(aws_route.nat) == 0
    error_message = "A private-only VPC has no internet path."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_name_outside_convention" {
  command = plan
  variables {
    vpc = { name = "Shop_VPC", cidr = "10.0.0.0/16", ir_resource_id = "vpc_main" }
  }
  expect_failures = [var.vpc]
}

run "rejects_oversized_vpc_cidr" {
  command = plan
  variables {
    vpc = { name = "shop-dev-main-vpc", cidr = "10.0.0.0/8", ir_resource_id = "vpc_main" }
  }
  expect_failures = [var.vpc]
}

run "rejects_subnet_cidr_that_is_not_a_network" {
  command = plan
  variables {
    subnets = {
      subnet_public_a = { name = "shop-dev-public-a-snet", cidr = "10.0.0.5/24", availability_zone = "us-east-1a", tier = "public", route_table = "public", ir_resource_id = "subnet_public_a" }
    }
    nat_gateways = {}
    route_tables = { public = { name = "shop-dev-public-rt" } }
  }
  expect_failures = [var.subnets]
}

run "rejects_unknown_tier" {
  command = plan
  variables {
    subnets = {
      subnet_public_a = { name = "shop-dev-public-a-snet", cidr = "10.0.0.0/24", availability_zone = "us-east-1a", tier = "dmz", route_table = "public", ir_resource_id = "subnet_public_a" }
    }
    nat_gateways = {}
    route_tables = { public = { name = "shop-dev-public-rt" } }
  }
  expect_failures = [var.subnets]
}

run "rejects_public_subnet_without_internet_gateway" {
  command = plan
  variables {
    internet_gateway = null
  }
  expect_failures = [aws_vpc.this]
}

run "rejects_nat_gateway_in_private_subnet" {
  command = plan
  variables {
    nat_gateways = {
      nat_a = { name = "shop-dev-a-nat", subnet = "subnet_app_a", ir_resource_id = "nat_a" }
      nat_b = { name = "shop-dev-b-nat", subnet = "subnet_public_b", ir_resource_id = "nat_b" }
    }
  }
  expect_failures = [aws_vpc.this]
}

run "rejects_route_table_mixing_public_and_private" {
  command = plan
  variables {
    subnets = {
      subnet_public_a = { name = "shop-dev-public-a-snet", cidr = "10.0.0.0/24", availability_zone = "us-east-1a", tier = "public", route_table = "public", ir_resource_id = "subnet_public_a" }
      subnet_data_a   = { name = "shop-dev-data-a-snet", cidr = "10.0.20.0/24", availability_zone = "us-east-1a", tier = "private_data", route_table = "public", ir_resource_id = "subnet_data_a" }
    }
    nat_gateways = {}
    route_tables = { public = { name = "shop-dev-public-rt" } }
  }
  expect_failures = [aws_vpc.this]
}

run "rejects_unknown_route_table" {
  command = plan
  variables {
    route_tables = {
      public = { name = "shop-dev-public-rt" }
      app_a  = { name = "shop-dev-app-a-rt", nat_gateway = "nat_a" }
      data   = { name = "shop-dev-data-rt" }
    }
  }
  expect_failures = [aws_vpc.this]
}

run "rejects_missing_mandatory_tag" {
  command = plan
  variables {
    tags = {
      Application = "shop"
      Environment = "dev"
      Owner       = "platform-team"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
    }
  }
  expect_failures = [var.tags]
}

run "rejects_tags_the_module_sets" {
  command = plan
  variables {
    tags = {
      Name        = "x"
      Application = "shop"
      Environment = "dev"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
    }
  }
  expect_failures = [var.tags]
}

run "rejects_short_log_retention" {
  command = plan
  variables {
    flow_logs = {
      log_group_name = "/shop/dev/main-vpc-flow"
      role_name      = "shop-dev-main-vpc-flow-role"
      kms_key_arn    = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
      retention_days = 30
    }
  }
  expect_failures = [var.flow_logs]
}

run "rejects_kms_alias_instead_of_key_arn" {
  command = plan
  variables {
    flow_logs = {
      log_group_name = "/shop/dev/main-vpc-flow"
      role_name      = "shop-dev-main-vpc-flow-role"
      kms_key_arn    = "alias/shop-dev-logs"
    }
  }
  expect_failures = [var.flow_logs]
}
