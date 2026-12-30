# Registry gate Lambda (DESIGN.md §4): the workflow's PackageTerraform state, after the agents
# report success and before the evidence is sealed. Independently checks that the generated
# Terraform uses only approved registry modules at their pinned versions (no resource or data
# blocks, only the aws provider, module zips unchanged, the plan agrees), then writes a
# deterministic terraform.zip and a manifest of file hashes under jobs/<id>/package/. A failure
# turns the job's outcome into needs_attention.
# Build the package first: scripts/build_lambda.sh registry_gate

locals {
  registry_gate_fn_name = "${var.name_prefix}-registry-gate-fn"
}

data "archive_file" "registry_gate" {
  type        = "zip"
  source_dir  = "${path.module}/../build/registry_gate"
  output_path = "${path.module}/../build/registry_gate.zip"
}

resource "aws_iam_role" "registry_gate_fn" {
  name               = "${local.registry_gate_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "registry_gate_fn" {
  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  # The attempt folder is listed by the gate itself, not taken from the job record.
  statement {
    sid       = "ListJobTerraform"
    actions   = ["s3:ListBucket"]
    resources = [module.artifacts_bucket.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["jobs/*/terraform/*", "jobs/*/validation/*"]
    }
  }

  statement {
    sid     = "ReadJobTerraform"
    actions = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/terraform/*",
      "${module.artifacts_bucket.arn}/jobs/*/validation/*",
    ]
  }

  # Only the gate writes here; the agents can't (infra/agents.tf).
  statement {
    sid       = "WritePackage"
    actions   = ["s3:PutObject"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/package/*"]
  }

  # Lets the gate tell a missing module zip (a failed check) from a denied read (a fault).
  statement {
    sid       = "ListRegistry"
    actions   = ["s3:ListBucket"]
    resources = [module.registry_bucket.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["registry/*", "modules/*"]
    }
  }

  statement {
    sid     = "ReadRegistry"
    actions = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [
      "${module.registry_bucket.arn}/registry/index.json",
      "${module.registry_bucket.arn}/modules/*",
    ]
  }

  statement {
    sid       = "EngineKeyViaServices"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.region}.amazonaws.com", "s3.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.registry_gate_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "registry_gate_fn" {
  name   = "${local.registry_gate_fn_name}-policy"
  role   = aws_iam_role.registry_gate_fn.id
  policy = data.aws_iam_policy_document.registry_gate_fn.json
}

resource "aws_cloudwatch_log_group" "registry_gate_fn" {
  name              = "/aws/lambda/${local.registry_gate_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "registry_gate" {
  function_name    = local.registry_gate_fn_name
  description      = "Registry gate: checks the generated Terraform uses only approved modules, then packages it"
  role             = aws_iam_role.registry_gate_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "registry_gate.handler.lambda_handler"
  filename         = data.archive_file.registry_gate.output_path
  source_code_hash = data.archive_file.registry_gate.output_base64sha256
  memory_size      = 512 # parses HCL and hashes every module zip it uses
  timeout          = 120

  environment {
    variables = {
      JOBS_TABLE       = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET = module.artifacts_bucket.id
      REGISTRY_BUCKET  = module.registry_bucket.id
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.registry_gate_fn.name
  }

  depends_on = [aws_iam_role_policy.registry_gate_fn]
}
