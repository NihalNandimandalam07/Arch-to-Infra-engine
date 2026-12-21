# Approved module: network-vpc. A VPC with tiered subnets, an internet gateway, NAT gateways,
# route tables, a locked-down default security group and flow logs. See README.md.

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  # Every resource gets var.tags plus its own Name and A2IResourceId. Resources the diagram
  # implies but doesn't draw (route tables, default SG, flow logs) carry the VPC's IR id.
  vpc_tags = merge(var.tags, { Name = var.vpc.name, A2IResourceId = var.vpc.ir_resource_id })

  # Route tables used by at least one public subnet get the internet route.
  public_route_tables = toset([for s in values(var.subnets) : s.route_table if s.tier == "public"])
  nat_route_tables    = { for k, rt in var.route_tables : k => rt if rt.nat_gateway != null }

  # The default security group gets the VPC's name with "default-sg" in place of "vpc".
  default_sg_name = "${trimsuffix(var.vpc.name, "-vpc")}-default-sg"

  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region
}

# ---- VPC -------------------------------------------------------------------------------------

resource "aws_vpc" "this" {
  cidr_block           = var.vpc.cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = local.vpc_tags

  lifecycle {
    precondition {
      condition     = alltrue([for s in values(var.subnets) : contains(keys(var.route_tables), s.route_table)])
      error_message = "Every subnet's route_table must be a key of var.route_tables."
    }
    precondition {
      # A route table is public (default route to the internet gateway) or private, never both.
      condition = alltrue([
        for rt in keys(var.route_tables) : length(distinct([
          for s in values(var.subnets) : s.tier == "public" if s.route_table == rt
        ])) <= 1
      ])
      error_message = "A route table can't be shared by public and private subnets."
    }
    precondition {
      condition     = var.internet_gateway != null || length(local.public_route_tables) == 0
      error_message = "Public subnets need an internet_gateway."
    }
    precondition {
      condition     = alltrue([for n in values(var.nat_gateways) : try(var.subnets[n.subnet].tier, "") == "public"])
      error_message = "Every NAT gateway must be placed in a public subnet of var.subnets."
    }
    precondition {
      condition     = alltrue([for rt in values(local.nat_route_tables) : contains(keys(var.nat_gateways), rt.nat_gateway)])
      error_message = "A route table's nat_gateway must be a key of var.nat_gateways."
    }
    precondition {
      condition     = alltrue([for k in keys(local.nat_route_tables) : !contains(local.public_route_tables, k)])
      error_message = "A route table used by public subnets can't route through a NAT gateway."
    }
  }
}

# No rules: nothing may use the default security group (CIS AWS 5.4). Workloads get their own
# security groups from the security-sg module.
resource "aws_default_security_group" "this" {
  vpc_id  = aws_vpc.this.id
  ingress = []
  egress  = []

  tags = merge(var.tags, { Name = local.default_sg_name, A2IResourceId = var.vpc.ir_resource_id })
}

# ---- Subnets ---------------------------------------------------------------------------------

resource "aws_subnet" "this" {
  for_each = var.subnets

  vpc_id            = aws_vpc.this.id
  cidr_block        = each.value.cidr
  availability_zone = each.value.availability_zone

  # Never assign public IPs automatically, even in public subnets: internet traffic reaches
  # workloads through the load balancer, and outbound traffic leaves through NAT.
  map_public_ip_on_launch = false

  tags = merge(var.tags, {
    Name          = each.value.name
    A2IResourceId = each.value.ir_resource_id
    Tier          = each.value.tier
  })
}

# ---- Internet gateway ------------------------------------------------------------------------

resource "aws_internet_gateway" "this" {
  count = var.internet_gateway == null ? 0 : 1

  vpc_id = aws_vpc.this.id

  tags = merge(var.tags, {
    Name          = var.internet_gateway.name
    A2IResourceId = var.internet_gateway.ir_resource_id
  })
}

# ---- NAT gateways ----------------------------------------------------------------------------

resource "aws_eip" "nat" {
  for_each = var.nat_gateways

  domain = "vpc"

  # The address belongs to its NAT gateway, so it carries the gateway's name and IR id.
  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })

  depends_on = [aws_internet_gateway.this]
}

resource "aws_nat_gateway" "this" {
  for_each = var.nat_gateways

  allocation_id = aws_eip.nat[each.key].id
  subnet_id     = aws_subnet.this[each.value.subnet].id

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = each.value.ir_resource_id })

  depends_on = [aws_internet_gateway.this]
}

# ---- Route tables ----------------------------------------------------------------------------

resource "aws_route_table" "this" {
  for_each = var.route_tables

  vpc_id = aws_vpc.this.id

  tags = merge(var.tags, { Name = each.value.name, A2IResourceId = var.vpc.ir_resource_id })
}

resource "aws_route" "internet" {
  for_each = local.public_route_tables

  route_table_id         = aws_route_table.this[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.this[0].id
}

resource "aws_route" "nat" {
  for_each = local.nat_route_tables

  route_table_id         = aws_route_table.this[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.this[each.value.nat_gateway].id
}

resource "aws_route_table_association" "this" {
  for_each = var.subnets

  subnet_id      = aws_subnet.this[each.key].id
  route_table_id = aws_route_table.this[each.value.route_table].id
}

# ---- Flow logs -------------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "flow_logs" {
  name              = var.flow_logs.log_group_name
  retention_in_days = var.flow_logs.retention_days
  kms_key_id        = var.flow_logs.kms_key_arn

  tags = merge(var.tags, { Name = var.flow_logs.log_group_name, A2IResourceId = var.vpc.ir_resource_id })
}

data "aws_iam_policy_document" "flow_logs_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["vpc-flow-logs.amazonaws.com"]
    }

    # Only flow logs in this account may use the role (confused-deputy protection).
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${local.partition}:ec2:${local.region}:${local.account_id}:vpc-flow-log/*"]
    }
  }
}

resource "aws_iam_role" "flow_logs" {
  name               = var.flow_logs.role_name
  assume_role_policy = data.aws_iam_policy_document.flow_logs_assume.json

  tags = merge(var.tags, { Name = var.flow_logs.role_name, A2IResourceId = var.vpc.ir_resource_id })
}

data "aws_iam_policy_document" "flow_logs" {
  # Write to this module's log group only.
  statement {
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
      "logs:DescribeLogStreams",
    ]
    resources = ["${aws_cloudwatch_log_group.flow_logs.arn}:*"]
  }
}

resource "aws_iam_role_policy" "flow_logs" {
  name   = "write-flow-logs"
  role   = aws_iam_role.flow_logs.id
  policy = data.aws_iam_policy_document.flow_logs.json
}

resource "aws_flow_log" "this" {
  vpc_id               = aws_vpc.this.id
  traffic_type         = var.flow_logs.traffic_type
  log_destination_type = "cloud-watch-logs"
  log_destination      = aws_cloudwatch_log_group.flow_logs.arn
  iam_role_arn         = aws_iam_role.flow_logs.arn

  tags = merge(var.tags, { Name = "${trimsuffix(var.vpc.name, "-vpc")}-flow", A2IResourceId = var.vpc.ir_resource_id })

  depends_on = [aws_iam_role_policy.flow_logs]
}
