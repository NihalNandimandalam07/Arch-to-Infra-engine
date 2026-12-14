# Engine API (DESIGN.md §5): API Gateway REST with IAM auth -> one Lambda (src/api/handler.py).
# Routes: POST /jobs, GET /jobs/{id}, GET /jobs/{id}/ir, POST /jobs/{id}/review.
# Build the package first: scripts/build_lambda.sh api

locals {
  api_fn_name = "${var.name_prefix}-api-fn"
}

# --- Lambda package -------------------------------------------------------------------------

data "archive_file" "api" {
  type        = "zip"
  source_dir  = "${path.module}/../build/api"
  output_path = "${path.module}/../build/api.zip"
}

# --- Lambda role: only what the handler does --------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "api_fn" {
  name               = "${local.api_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "api_fn" {
  statement {
    sid       = "JobsTable"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  # Presigned uploads act with this role's permissions, so it may write only diagram uploads.
  statement {
    sid       = "UploadDiagrams"
    actions   = ["s3:PutObject"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/input/diagram.*"]
  }

  # GET /jobs/{id}/ir returns the IR and a short-lived link to the normalised diagram.
  statement {
    sid     = "ReadIRAndDiagram"
    actions = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/ir/extracted.json",
      "${module.artifacts_bucket.arn}/jobs/*/ir/reviewed.json",
      "${module.artifacts_bucket.arn}/jobs/*/input/normalized.png",
    ]
  }

  # POST /jobs/{id}/review writes the reviewed IR and the review record. (Presigned uploads
  # can't reach these keys: the upload policy pins the exact diagram key.)
  statement {
    sid     = "WriteReview"
    actions = ["s3:PutObject"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/ir/reviewed.json",
      "${module.artifacts_bucket.arn}/jobs/*/ir/review.json",
    ]
  }

  # Resumes the workflow waiting in ReviewIR. SendTaskSuccess has no resource type, so it can
  # only be granted on "*": the secret task token, stored on the job, is what authorises it.
  statement {
    sid       = "ResumeWorkflow"
    actions   = ["states:SendTaskSuccess"]
    resources = ["*"]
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
    resources = ["${aws_cloudwatch_log_group.api_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "api_fn" {
  name   = "${local.api_fn_name}-policy"
  role   = aws_iam_role.api_fn.id
  policy = data.aws_iam_policy_document.api_fn.json
}

# --- Lambda function --------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "api_fn" {
  name              = "/aws/lambda/${local.api_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "api" {
  function_name    = local.api_fn_name
  description      = "Engine API: jobs, IR and review"
  role             = aws_iam_role.api_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "api.handler.lambda_handler"
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256
  memory_size      = 512 # validating a reviewed IR
  timeout          = 25  # API Gateway gives up at 29 s

  environment {
    variables = {
      JOBS_TABLE             = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET       = module.artifacts_bucket.id
      UPLOAD_EXPIRES_SECONDS = "900"
      MAX_UPLOAD_BYTES       = tostring(local.max_upload_bytes)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.api_fn.name
  }

  depends_on = [aws_iam_role_policy.api_fn]
}

# --- API Gateway ------------------------------------------------------------------------------

resource "aws_api_gateway_rest_api" "this" {
  name        = "${var.name_prefix}-api"
  description = "Diagram-to-infrastructure engine API"

  endpoint_configuration {
    types = ["REGIONAL"]
  }
}

resource "aws_api_gateway_resource" "jobs" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_rest_api.this.root_resource_id
  path_part   = "jobs"
}

resource "aws_api_gateway_resource" "job" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.jobs.id
  path_part   = "{id}"
}

resource "aws_api_gateway_resource" "job_ir" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.job.id
  path_part   = "ir"
}

resource "aws_api_gateway_resource" "job_review" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.job.id
  path_part   = "review"
}

locals {
  # Every route is IAM-authenticated and proxied to the same Lambda.
  api_routes = {
    create_job    = { resource_id = aws_api_gateway_resource.jobs.id, method = "POST" }
    get_job       = { resource_id = aws_api_gateway_resource.job.id, method = "GET" }
    get_ir        = { resource_id = aws_api_gateway_resource.job_ir.id, method = "GET" }
    submit_review = { resource_id = aws_api_gateway_resource.job_review.id, method = "POST" }
  }
}

resource "aws_api_gateway_method" "route" {
  for_each = local.api_routes

  rest_api_id   = aws_api_gateway_rest_api.this.id
  resource_id   = each.value.resource_id
  http_method   = each.value.method
  authorization = "AWS_IAM"
}

resource "aws_api_gateway_integration" "route" {
  for_each = local.api_routes

  rest_api_id             = aws_api_gateway_rest_api.this.id
  resource_id             = each.value.resource_id
  http_method             = aws_api_gateway_method.route[each.key].http_method
  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = aws_lambda_function.api.invoke_arn
}

resource "aws_lambda_permission" "api" {
  statement_id  = "AllowApiGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.this.execution_arn}/*/*"
}

resource "aws_api_gateway_deployment" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id

  # Redeploy whenever a route changes.
  triggers = {
    routes = sha1(jsonencode([
      aws_api_gateway_resource.jobs.id,
      aws_api_gateway_resource.job.id,
      aws_api_gateway_resource.job_ir.id,
      aws_api_gateway_resource.job_review.id,
      [for k, m in aws_api_gateway_method.route : [m.id, m.authorization]],
      [for k, i in aws_api_gateway_integration.route : [i.id, i.uri]],
    ]))
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_cloudwatch_log_group" "api_access" {
  name              = "/aws/apigateway/${var.name_prefix}-api"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_api_gateway_stage" "v1" {
  rest_api_id   = aws_api_gateway_rest_api.this.id
  deployment_id = aws_api_gateway_deployment.this.id
  stage_name    = "v1"

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api_access.arn
    format = jsonencode({
      requestId    = "$context.requestId"
      requestTime  = "$context.requestTime"
      httpMethod   = "$context.httpMethod"
      resourcePath = "$context.resourcePath"
      status       = "$context.status"
      latencyMs    = "$context.responseLatency"
      caller       = "$context.identity.userArn"
      sourceIp     = "$context.identity.sourceIp"
      errorMessage = "$context.error.message"
    })
  }

  depends_on = [aws_api_gateway_account.this]
}

resource "aws_api_gateway_method_settings" "all" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.v1.stage_name
  method_path = "*/*"

  settings {
    throttling_burst_limit = 20
    throttling_rate_limit  = 10
    metrics_enabled        = true
  }
}

# --- Account-wide API Gateway logging role ----------------------------------------------------
# API Gateway needs one role per account/region to write logs. It's an account-level setting,
# so skip it (manage_apigw_logging_role = false) if the account already has one configured.

data "aws_iam_policy_document" "apigw_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["apigateway.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "apigw_logging" {
  count = var.manage_apigw_logging_role ? 1 : 0

  name               = "${var.name_prefix}-apigw-logging-role"
  assume_role_policy = data.aws_iam_policy_document.apigw_assume.json
}

resource "aws_iam_role_policy_attachment" "apigw_logging" {
  count = var.manage_apigw_logging_role ? 1 : 0

  role       = aws_iam_role.apigw_logging[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs"
}

resource "aws_api_gateway_account" "this" {
  count = var.manage_apigw_logging_role ? 1 : 0

  cloudwatch_role_arn = aws_iam_role.apigw_logging[0].arn
  depends_on          = [aws_iam_role_policy_attachment.apigw_logging]
}
