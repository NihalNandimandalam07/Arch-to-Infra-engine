# Evidence recorder (DESIGN.md §13.1): the only writer to the evidence bucket (see storage.tf).
# Called by the job workflow at each checkpoint. Build the package first:
#   scripts/build_lambda.sh evidence

locals {
  evidence_fn_name = "${var.name_prefix}-record-evidence-fn"
}

data "archive_file" "evidence" {
  type        = "zip"
  source_dir  = "${path.module}/../build/evidence"
  output_path = "${path.module}/../build/evidence.zip"
}

resource "aws_iam_role" "evidence_fn" {
  name               = "${local.evidence_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "evidence_fn" {
  # Source of the copies: exact versions of a job's files. Tagging reads are part of CopyObject.
  statement {
    sid = "ReadArtifacts"
    actions = [
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:GetObjectTagging",
      "s3:GetObjectVersionTagging",
    ]
    resources = ["${module.artifacts_bucket.arn}/jobs/*"]
  }

  # Write sealed copies, snapshots and manifests; read them back to verify on retries.
  statement {
    sid       = "WriteEvidence"
    actions   = ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.evidence_bucket.arn}/jobs/*"]
  }

  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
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
    resources = ["${aws_cloudwatch_log_group.evidence_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "evidence_fn" {
  name   = "${local.evidence_fn_name}-policy"
  role   = aws_iam_role.evidence_fn.id
  policy = data.aws_iam_policy_document.evidence_fn.json
}

resource "aws_cloudwatch_log_group" "evidence_fn" {
  name              = "/aws/lambda/${local.evidence_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "evidence" {
  function_name    = local.evidence_fn_name
  description      = "Seals verified copies of job files in the Object Lock evidence bucket"
  role             = aws_iam_role.evidence_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "evidence.recorder.lambda_handler"
  filename         = data.archive_file.evidence.output_path
  source_code_hash = data.archive_file.evidence.output_base64sha256
  memory_size      = 512
  timeout          = 60

  environment {
    variables = {
      JOBS_TABLE       = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET = module.artifacts_bucket.id
      EVIDENCE_BUCKET  = module.evidence_bucket.id
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.evidence_fn.name
  }

  depends_on = [aws_iam_role_policy.evidence_fn]
}
