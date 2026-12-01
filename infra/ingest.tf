# Ingest & Preprocess (DESIGN.md §4): verifies an uploaded diagram and writes the normalised PNG.
# Called by the job workflow (workflow.tf). Build the package first: scripts/build_lambda.sh ingest

locals {
  ingest_fn_name   = "${var.name_prefix}-ingest-fn"
  max_upload_bytes = 10 * 1024 * 1024
}

data "archive_file" "ingest" {
  type        = "zip"
  source_dir  = "${path.module}/../build/ingest"
  output_path = "${path.module}/../build/ingest.zip"
}

resource "aws_iam_role" "ingest_fn" {
  name               = "${local.ingest_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "ingest_fn" {
  # Read only the uploaded original (any version, so the exact uploaded bytes are processed).
  statement {
    sid       = "ReadUploads"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/input/diagram.*"]
  }

  # Write only the two outputs. It cannot write diagram.*, so it can never re-trigger itself.
  statement {
    sid     = "WriteOutputs"
    actions = ["s3:PutObject"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/input/normalized.png",
      "${module.artifacts_bucket.arn}/jobs/*/input/ingest.json",
    ]
  }

  # Claim and finish jobs; it never creates or deletes them.
  statement {
    sid       = "UpdateJobs"
    actions   = ["dynamodb:UpdateItem"]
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
    resources = ["${aws_cloudwatch_log_group.ingest_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "ingest_fn" {
  name   = "${local.ingest_fn_name}-policy"
  role   = aws_iam_role.ingest_fn.id
  policy = data.aws_iam_policy_document.ingest_fn.json
}

resource "aws_cloudwatch_log_group" "ingest_fn" {
  name              = "/aws/lambda/${local.ingest_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "ingest" {
  function_name    = local.ingest_fn_name
  description      = "Verifies uploaded diagrams and writes the normalised PNG"
  role             = aws_iam_role.ingest_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "ingest.handler.lambda_handler"
  filename         = data.archive_file.ingest.output_path
  source_code_hash = data.archive_file.ingest.output_base64sha256
  memory_size      = 2048 # image decoding and PDF rendering; more memory also means more CPU
  timeout          = 120

  environment {
    variables = {
      JOBS_TABLE       = aws_dynamodb_table.jobs.name
      MAX_UPLOAD_BYTES = tostring(local.max_upload_bytes)
      MAX_LONG_EDGE    = tostring(var.diagram_max_long_edge)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.ingest_fn.name
  }

  depends_on = [aws_iam_role_policy.ingest_fn]
}
