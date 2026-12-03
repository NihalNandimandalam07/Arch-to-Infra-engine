# Job workflow (DESIGN.md §4): Step Functions, started by an EventBridge rule when a diagram is
# uploaded. Contains Ingest, the intake evidence checkpoint and Extract; Review IR and later
# states are added next.

locals {
  workflow_name = "${var.name_prefix}-job-workflow"

  # Retry transient Lambda service errors only; errors raised by our code are not retried.
  lambda_retry = [{
    ErrorEquals = [
      "Lambda.ServiceException",
      "Lambda.AWSLambdaException",
      "Lambda.SdkClientException",
      "Lambda.TooManyRequestsException",
    ]
    IntervalSeconds = 2
    MaxAttempts     = 3
    BackoffRate     = 2
  }]

  workflow_definition = {
    Comment = "Diagram-to-infrastructure job. Input: the S3 Object Created event."
    StartAt = "Prepare"
    States = {
      # Pull what later states need out of the S3 event. The job id is the 2nd key segment:
      # jobs/<job_id>/input/diagram.<ext>
      Prepare = {
        Type = "Pass"
        Parameters = {
          "job_id.$"        = "States.ArrayGetItem(States.StringSplit($.detail.object.key, '/'), 1)"
          "execution_arn.$" = "$$.Execution.Id"
          "s3.$"            = "$.detail"
        }
        Next = "Ingest"
      }

      Ingest = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.ingest.arn
          "Payload.$"  = "$"
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.ingest"
        TimeoutSeconds = 180
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "IngestFailed" }]
        Next           = "IngestOutcome"
      }

      IngestOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.ingest.result.status", StringEquals = "INGESTED", Next = "RecordIntakeEvidence" },
          { Variable = "$.ingest.result.status", StringEquals = "IGNORED", Next = "Ignored" },
        ]
        Default = "Rejected" # FAILED: the Lambda already recorded the reason on the job
      }

      # Seal the original diagram, the normalised PNG and the request in the evidence bucket.
      RecordIntakeEvidence = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.evidence.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            checkpoint        = "intake"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.evidence"
        TimeoutSeconds = 90
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "EvidenceFailed" }]
        Next           = "Extract"
      }

      # Read the diagram with Claude and write the extracted IR (one model call plus at most
      # one correction round, so allow up to the Lambda's 15 minutes).
      Extract = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.extraction.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.extraction"
        TimeoutSeconds = 930
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "ExtractFailed" }]
        Next           = "ExtractOutcome"
      }

      ExtractOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.extraction.result.status", StringEquals = "EXTRACTED", Next = "Extracted" },
        ]
        Default = "ExtractionRejected" # FAILED: the Lambda already recorded the reason on the job
      }

      # Placeholder end state: becomes "ReviewIR" (email + wait for the engineer) next.
      Extracted = { Type = "Succeed" }

      ExtractionRejected = {
        Type  = "Fail"
        Error = "ExtractionRejected"
        Cause = "No usable architecture could be extracted; see the job's failure field."
      }

      # Duplicate event, or an upload with no matching job: nothing to do.
      Ignored = { Type = "Succeed" }

      Rejected = {
        Type  = "Fail"
        Error = "IngestRejected"
        Cause = "The upload was rejected; see the job's failure field."
      }

      # Which stage failed, for the job's failure record.
      IngestFailed = {
        Type       = "Pass"
        Result     = { stage = "ingest", code = "internal_error" }
        ResultPath = "$.failed"
        Next       = "MarkFailed"
      }
      EvidenceFailed = {
        Type       = "Pass"
        Result     = { stage = "evidence", code = "evidence_not_recorded" }
        ResultPath = "$.failed"
        Next       = "MarkFailed"
      }
      ExtractFailed = {
        Type       = "Pass"
        Result     = { stage = "extraction", code = "internal_error" }
        ResultPath = "$.failed"
        Next       = "MarkFailed"
      }

      # Unexpected error: record it on the job, unless another execution owns the job.
      MarkFailed = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::dynamodb:updateItem"
        Parameters = {
          TableName                = aws_dynamodb_table.jobs.name
          Key                      = { job_id = { "S.$" = "$.job_id" } }
          UpdateExpression         = "SET #s = :failed, failure = :failure, updated_at = :now"
          ConditionExpression      = "execution_arn = :me OR (attribute_not_exists(execution_arn) AND #s = :created)"
          ExpressionAttributeNames = { "#s" = "status" }
          ExpressionAttributeValues = {
            ":failed"  = { S = "FAILED" }
            ":created" = { S = "CREATED" }
            ":me"      = { "S.$" = "$.execution_arn" }
            ":now"     = { "S.$" = "$$.State.EnteredTime" }
            ":failure" = {
              M = {
                code    = { "S.$" = "$.failed.code" }
                message = { "S.$" = "$.error.Error" }
                stage   = { "S.$" = "$.failed.stage" }
              }
            }
          }
        }
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.mark_failed_error", Next = "WorkflowFailed" }]
        Next  = "WorkflowFailed"
      }

      WorkflowFailed = {
        Type  = "Fail"
        Error = "WorkflowFailed"
        Cause = "Unexpected error; see the execution history."
      }
    }
  }
}

# --- State machine ----------------------------------------------------------------------------

data "aws_iam_policy_document" "states_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "workflow" {
  name               = "${local.workflow_name}-role"
  assume_role_policy = data.aws_iam_policy_document.states_assume.json
}

data "aws_iam_policy_document" "workflow" {
  statement {
    sid     = "InvokeSteps"
    actions = ["lambda:InvokeFunction"]
    resources = [
      aws_lambda_function.ingest.arn,
      "${aws_lambda_function.ingest.arn}:*",
      aws_lambda_function.evidence.arn,
      "${aws_lambda_function.evidence.arn}:*",
      aws_lambda_function.extraction.arn,
      "${aws_lambda_function.extraction.arn}:*",
    ]
  }

  statement {
    sid       = "MarkJobsFailed"
    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  statement {
    sid       = "EngineKeyViaDynamoDB"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.region}.amazonaws.com"]
    }
  }

  # Step Functions logging uses CloudWatch Logs "vended log" delivery, which only supports "*".
  statement {
    sid = "LogDelivery"
    actions = [
      "logs:CreateLogDelivery",
      "logs:GetLogDelivery",
      "logs:UpdateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:DescribeResourcePolicies",
      "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "workflow" {
  name   = "${local.workflow_name}-policy"
  role   = aws_iam_role.workflow.id
  policy = data.aws_iam_policy_document.workflow.json
}

resource "aws_cloudwatch_log_group" "workflow" {
  name              = "/aws/vendedlogs/states/${local.workflow_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_sfn_state_machine" "workflow" {
  name       = local.workflow_name
  role_arn   = aws_iam_role.workflow.arn
  type       = "STANDARD"
  definition = jsonencode(local.workflow_definition)

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.workflow.arn}:*"
    include_execution_data = false # job data stays in DynamoDB/S3, not in logs
    level                  = "ALL"
  }

  depends_on = [aws_iam_role_policy.workflow]
}

# --- Trigger: diagram uploaded -> start the workflow -----------------------------------------

resource "aws_cloudwatch_event_rule" "diagram_uploaded" {
  name        = "${var.name_prefix}-diagram-uploaded-rule"
  description = "Starts the job workflow when a diagram is uploaded to the artifacts bucket"

  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [module.artifacts_bucket.id] }
      object = { key = [{ wildcard = "jobs/*/input/diagram.*" }] }
    }
  })
}

data "aws_iam_policy_document" "events_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "events_start_workflow" {
  name               = "${var.name_prefix}-events-start-workflow-role"
  assume_role_policy = data.aws_iam_policy_document.events_assume.json
}

resource "aws_iam_role_policy" "events_start_workflow" {
  name = "${var.name_prefix}-events-start-workflow-policy"
  role = aws_iam_role.events_start_workflow.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "states:StartExecution"
      Resource = aws_sfn_state_machine.workflow.arn
    }]
  })
}

resource "aws_cloudwatch_event_target" "start_workflow" {
  rule     = aws_cloudwatch_event_rule.diagram_uploaded.name
  arn      = aws_sfn_state_machine.workflow.arn
  role_arn = aws_iam_role.events_start_workflow.arn

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}
