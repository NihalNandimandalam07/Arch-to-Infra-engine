# Generation Lambda (DESIGN.md §4): the workflow's link to the agents.
#   start     ExecuteAgents (waitForTaskToken): marks the job GENERATING and invokes the AgentCore
#             runtime (infra/agents.tf) with the task token; the runtime answers it.
#   complete  CompleteGeneration: sets GENERATED / NEEDS_ATTENTION / FAILED from the outcome the
#             runtime recorded on the job and emails it (once) through the notifications topic.
# Build the package first: scripts/build_lambda.sh generation

locals {
  generation_fn_name = "${var.name_prefix}-generation-fn"
}

data "archive_file" "generation" {
  type        = "zip"
  source_dir  = "${path.module}/../build/generation"
  output_path = "${path.module}/../build/generation.zip"
}

resource "aws_iam_role" "generation_fn" {
  name               = "${local.generation_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "generation_fn" {
  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  # The runtime and its DEFAULT endpoint (the qualifier).
  statement {
    sid     = "StartAgents"
    actions = ["bedrock-agentcore:InvokeAgentRuntime"]
    resources = [
      aws_bedrockagentcore_agent_runtime.generation.agent_runtime_arn,
      "${aws_bedrockagentcore_agent_runtime.generation.agent_runtime_arn}/*",
    ]
  }

  statement {
    sid       = "SendOutcomeEmail"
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
      values   = ["dynamodb.${var.region}.amazonaws.com", "sns.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.generation_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "generation_fn" {
  name   = "${local.generation_fn_name}-policy"
  role   = aws_iam_role.generation_fn.id
  policy = data.aws_iam_policy_document.generation_fn.json
}

resource "aws_cloudwatch_log_group" "generation_fn" {
  name              = "/aws/lambda/${local.generation_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "generation" {
  function_name    = local.generation_fn_name
  description      = "Generation: starts the agents on AgentCore, then sets the job's final status and emails it"
  role             = aws_iam_role.generation_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "generation.handler.lambda_handler"
  filename         = data.archive_file.generation.output_path
  source_code_hash = data.archive_file.generation.output_base64sha256
  memory_size      = 256
  timeout          = 120 # a cold AgentCore session loads the registry before it answers

  environment {
    variables = {
      JOBS_TABLE              = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET        = module.artifacts_bucket.id
      AGENT_RUNTIME_ARN       = aws_bedrockagentcore_agent_runtime.generation.agent_runtime_arn
      AGENT_RUNTIME_QUALIFIER = "DEFAULT"
      NOTIFY_TOPIC_ARN        = aws_sns_topic.notifications.arn
      API_URL                 = aws_api_gateway_stage.v1.invoke_url
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.generation_fn.name
  }

  depends_on = [aws_iam_role_policy.generation_fn]
}
