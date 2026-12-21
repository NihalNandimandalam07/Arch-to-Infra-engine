# Approved module: security-iam-role. One IAM role with a narrow trust policy, least-privilege
# access rendered from the IR's intents, and an instance profile for EC2. See README.md.

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region

  is_ec2 = var.role.assumed_by == "ec2"

  service_principal = {
    ec2            = "ec2.amazonaws.com"
    rds_monitoring = "monitoring.rds.amazonaws.com"
  }[var.role.assumed_by]

  # AWS managed policies the module may attach. Nothing else is attached.
  managed_policy_arns = toset(compact([
    local.is_ec2 && var.role.ssm_access ? "arn:${local.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore" : "",
    local.is_ec2 && var.role.cloudwatch_agent ? "arn:${local.partition}:iam::aws:policy/CloudWatchAgentServerPolicy" : "",
    var.role.assumed_by == "rds_monitoring" ? "arn:${local.partition}:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole" : "",
  ]))

  # ---- access intents -> statements ----------------------------------------------------------
  # Every statement names its resources exactly; none uses "*".

  s3_statements = flatten([
    for i, b in var.access.s3_buckets : [
      for s in [
        {
          sid       = "S3List${i}"
          actions   = ["s3:ListBucket"]
          resources = [b.bucket_arn]
          # With a prefix, listing is limited to that prefix too.
          conditions = [for p in compact([b.prefix]) : { test = "StringLike", variable = "s3:prefix", values = ["${p}*"] }]
          when       = b.level != "write"
        },
        {
          sid        = "S3Read${i}"
          actions    = ["s3:GetObject", "s3:GetObjectVersion"]
          resources  = ["${b.bucket_arn}/${(b.prefix == null ? "" : b.prefix)}*"]
          conditions = []
          when       = b.level != "write"
        },
        {
          sid        = "S3Write${i}"
          actions    = b.level == "read_write" ? ["s3:PutObject", "s3:AbortMultipartUpload", "s3:DeleteObject"] : ["s3:PutObject", "s3:AbortMultipartUpload"]
          resources  = ["${b.bucket_arn}/${(b.prefix == null ? "" : b.prefix)}*"]
          conditions = []
          when       = b.level != "read"
        },
      ] : s if s.when
    ]
  ])

  kms_actions = {
    read       = ["kms:Decrypt", "kms:DescribeKey"]
    write      = ["kms:Encrypt", "kms:GenerateDataKey*", "kms:DescribeKey"]
    read_write = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*", "kms:DescribeKey"]
  }

  kms_statements = [
    for i, k in var.access.kms_keys : {
      sid       = "KmsUse${i}"
      actions   = local.kms_actions[k.level]
      resources = [k.key_arn]
      # The key can be used only when one of these services asks on the role's behalf.
      conditions = [{
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = [for s in k.via_services : "${s}.${local.region}.amazonaws.com"]
      }]
      when = true
    }
  ]

  log_statements = [
    for i, l in var.access.log_groups : {
      sid        = "LogsWrite${i}"
      actions    = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
      resources  = ["${l.log_group_arn}:*"]
      conditions = []
      when       = true
    }
  ]

  statements = concat(local.s3_statements, local.kms_statements, local.log_statements)
}

# ---- Trust -----------------------------------------------------------------------------------

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = [local.service_principal]
    }

    # RDS assumes the monitoring role on behalf of databases; only this account's may use it
    # (confused-deputy protection, as the RDS guide recommends).
    dynamic "condition" {
      for_each = var.role.assumed_by == "rds_monitoring" ? [1] : []

      content {
        test     = "StringEquals"
        variable = "aws:SourceAccount"
        values   = [local.account_id]
      }
    }
  }
}

# ---- Role ------------------------------------------------------------------------------------

resource "aws_iam_role" "this" {
  name                 = var.role.name
  description          = var.role.description
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = var.role.max_session_duration
  permissions_boundary = var.permissions_boundary_arn

  tags = merge(var.tags, { Name = var.role.name, A2IResourceId = var.role.ir_resource_id })

  lifecycle {
    precondition {
      condition = var.role.assumed_by == "ec2" || (
        length(var.access.s3_buckets) + length(var.access.kms_keys) + length(var.access.log_groups) == 0
      )
      error_message = "An rds_monitoring role gets only the AWS managed monitoring policy; it takes no access."
    }
  }
}

data "aws_iam_policy_document" "access" {
  count = length(local.statements) > 0 ? 1 : 0

  dynamic "statement" {
    for_each = local.statements

    content {
      sid       = statement.value.sid
      actions   = statement.value.actions
      resources = statement.value.resources

      dynamic "condition" {
        for_each = statement.value.conditions

        content {
          test     = condition.value.test
          variable = condition.value.variable
          values   = condition.value.values
        }
      }
    }
  }
}

resource "aws_iam_role_policy" "access" {
  count = length(local.statements) > 0 ? 1 : 0

  name   = "access"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.access[0].json
}

resource "aws_iam_role_policy_attachment" "managed" {
  for_each = local.managed_policy_arns

  role       = aws_iam_role.this.name
  policy_arn = each.value
}

resource "aws_iam_instance_profile" "this" {
  count = local.is_ec2 ? 1 : 0

  name = var.role.name
  role = aws_iam_role.this.name

  tags = merge(var.tags, { Name = var.role.name, A2IResourceId = var.role.ir_resource_id })
}
