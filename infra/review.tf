# Review IR (DESIGN.md §4, §6.1): the Lambda behind the workflow's ReviewIR and CompleteReview
# states. It emails the reviewers and stores the task token the API uses to resume the workflow.
# Build the package first: scripts/build_lambda.sh review

locals {
  review_fn_name = "${var.name_prefix}-review-fn"
}

data "archive_file" "review" {
  type        = "zip"
  source_dir  = "${path.module}/../build/review"
  output_path = "${path.module}/../build/review.zip"
}

resource "aws_iam_role" "review_fn" {
  name               = "${local.review_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "review_fn" {
  # The email summarises the extracted IR.
  statement {
    sid       = "ReadExtractedIR"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/ir/extracted.json"]
  }

  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  statement {
    sid       = "SendReviewEmail"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.notifications.arn]
  }

  statement {
    sid       = "EngineKeyViaServices"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values = [
        "dynamodb.${var.region}.amazonaws.com",
        "s3.${var.region}.amazonaws.com",
        "sns.${var.region}.amazonaws.com",
      ]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.review_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "review_fn" {
  name   = "${local.review_fn_name}-policy"
  role   = aws_iam_role.review_fn.id
  policy = data.aws_iam_policy_document.review_fn.json
}

resource "aws_cloudwatch_log_group" "review_fn" {
  name              = "/aws/lambda/${local.review_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "review" {
  function_name    = local.review_fn_name
  description      = "Review IR: emails reviewers, stores the task token, applies the submitted review"
  role             = aws_iam_role.review_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "review.handler.lambda_handler"
  filename         = data.archive_file.review.output_path
  source_code_hash = data.archive_file.review.output_base64sha256
  memory_size      = 256
  timeout          = 30

  environment {
    variables = {
      JOBS_TABLE          = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET    = module.artifacts_bucket.id
      REVIEW_TOPIC_ARN    = aws_sns_topic.notifications.arn
      REVIEW_TIMEOUT_DAYS = tostring(var.review_timeout_days)
      API_URL             = aws_api_gateway_stage.v1.invoke_url
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.review_fn.name
  }

  depends_on = [aws_iam_role_policy.review_fn]
}
