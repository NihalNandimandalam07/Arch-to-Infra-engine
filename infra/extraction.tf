# Diagram extraction (DESIGN.md §4): diagram image -> Architecture IR, using Claude through the
# Anthropic Messages API on Amazon Bedrock (the bedrock-mantle endpoint), then a Bedrock
# Guardrail over every text field read from the diagram. Build the package first:
#   scripts/build_lambda.sh extraction

locals {
  extraction_fn_name = "${var.name_prefix}-extract-fn"
}

# --- Guardrail: prompt-attack filter on diagram text -------------------------------------------
# Diagram text is data, but it ends up in prompts for later agents. The extraction Lambda runs
# every label, note and question through ApplyGuardrail (source INPUT) and fails the job if the
# prompt-attack filter intervenes. The guardrail holds configuration only, no job data.

resource "aws_bedrock_guardrail" "diagram_text" {
  name                      = "${var.name_prefix}-diagram-text-guardrail"
  description               = "Screens text read from architecture diagrams for prompt attacks."
  blocked_input_messaging   = "Diagram text was blocked by the prompt-attack filter."
  blocked_outputs_messaging = "Blocked."

  content_policy_config {
    filters_config {
      type            = "PROMPT_ATTACK"
      input_strength  = "HIGH"
      output_strength = "NONE" # prompt-attack filtering applies to input only
    }
  }
}

# A numbered, immutable version; the Lambda uses this, never the editable DRAFT.
resource "aws_bedrock_guardrail_version" "diagram_text" {
  guardrail_arn = aws_bedrock_guardrail.diagram_text.guardrail_arn
  description   = "Used by ${local.extraction_fn_name}"

  lifecycle {
    replace_triggered_by = [aws_bedrock_guardrail.diagram_text]
  }
}

# --- Lambda ------------------------------------------------------------------------------------

data "archive_file" "extraction" {
  type        = "zip"
  source_dir  = "${path.module}/../build/extraction"
  output_path = "${path.module}/../build/extraction.zip"
}

resource "aws_iam_role" "extraction_fn" {
  name               = "${local.extraction_fn_name}-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "extraction_fn" {
  statement {
    sid       = "ReadNormalizedDiagram"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/input/normalized.png"]
  }

  # Only its own outputs: the reviewed IR and review record belong to the review step.
  statement {
    sid     = "WriteIR"
    actions = ["s3:PutObject"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/ir/extracted.json",
      "${module.artifacts_bucket.arn}/jobs/*/ir/extraction.json",
    ]
  }

  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  # Claude through the Anthropic Messages API on Bedrock. Inference is authorised on the
  # account's Bedrock projects; there is no per-model resource on this endpoint, so the model is
  # fixed by the Lambda's MODEL_ID setting (and limited by the organisation's SCP).
  statement {
    sid       = "InvokeClaude"
    actions   = ["bedrock-mantle:CreateInference"]
    resources = ["arn:${data.aws_partition.current.partition}:bedrock-mantle:${var.region}:${local.account_id}:project/*"]
  }

  statement {
    sid       = "ScreenDiagramText"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [aws_bedrock_guardrail.diagram_text.guardrail_arn]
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
    resources = ["${aws_cloudwatch_log_group.extraction_fn.arn}:*"]
  }
}

resource "aws_iam_role_policy" "extraction_fn" {
  name   = "${local.extraction_fn_name}-policy"
  role   = aws_iam_role.extraction_fn.id
  policy = data.aws_iam_policy_document.extraction_fn.json
}

resource "aws_cloudwatch_log_group" "extraction_fn" {
  name              = "/aws/lambda/${local.extraction_fn_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_lambda_function" "extraction" {
  function_name    = local.extraction_fn_name
  description      = "Reads the diagram with Claude on Bedrock and writes the extracted Architecture IR"
  role             = aws_iam_role.extraction_fn.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "extraction.handler.lambda_handler"
  filename         = data.archive_file.extraction.output_path
  source_code_hash = data.archive_file.extraction.output_base64sha256
  memory_size      = 1024
  timeout          = 900 # two model calls (one correction round) on a large diagram

  environment {
    variables = {
      JOBS_TABLE            = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET      = module.artifacts_bucket.id
      MODEL_ID              = var.extraction_model_id
      MODEL_EFFORT          = var.extraction_effort
      MODEL_TIMEOUT_SECONDS = "300"
      MAX_OUTPUT_TOKENS     = "32000"
      GUARDRAIL_ID          = aws_bedrock_guardrail.diagram_text.guardrail_id
      GUARDRAIL_VERSION     = aws_bedrock_guardrail_version.diagram_text.version
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.extraction_fn.name
  }

  depends_on = [aws_iam_role_policy.extraction_fn]
}
