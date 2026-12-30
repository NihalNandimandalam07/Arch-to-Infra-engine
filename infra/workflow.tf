# Job workflow (DESIGN.md §4): Step Functions, started by an EventBridge rule when a diagram is
# uploaded. Contains Ingest, the intake evidence checkpoint, Extract, Review IR (email, wait for
# the engineer, review evidence checkpoint) and Execute Agents (AgentCore + CodeBuild validation,
# registry gate and packaging, validation or closure evidence checkpoint, outcome email).
# Approval comes later.

locals {
  workflow_name = "${var.name_prefix}-job-workflow"

  # ExecuteAgents: the runtime heartbeats every 60 s; the whole job (agents + up to 3 CodeBuild
  # validations) must finish within generation_timeout_hours, below the session's 8 h lifetime.
  generation_heartbeat_seconds = 600
  generation_timeout_seconds   = var.generation_timeout_hours * 3600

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
          { Variable = "$.extraction.result.status", StringEquals = "EXTRACTED", Next = "ReviewIR" },
        ]
        Default = "ExtractionRejected" # FAILED: the Lambda already recorded the reason on the job
      }

      # Email the reviewers and wait (up to review_timeout_days) for POST /jobs/{id}/review,
      # which resumes this task with SendTaskSuccess using the token stored on the job.
      ReviewIR = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke.waitForTaskToken"
        Parameters = {
          FunctionName = aws_lambda_function.review.arn
          Payload = {
            action            = "request"
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            "task_token.$"    = "$$.Task.Token"
          }
        }
        ResultPath     = "$.review_decision"
        TimeoutSeconds = var.review_timeout_days * 86400
        Retry          = local.lambda_retry
        Catch = [
          { ErrorEquals = ["States.Timeout"], ResultPath = "$.error", Next = "MarkReviewTimedOut" },
          { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "ReviewFailed" },
        ]
        Next = "CompleteReview"
      }

      # Apply the submitted review to the job: REVIEWED (accepted) or REJECTED.
      CompleteReview = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.review.arn
          Payload = {
            action            = "complete"
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.review"
        TimeoutSeconds = 60
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "ReviewFailed" }]
        Next           = "RecordReviewEvidence"
      }

      # Seal what the engineer was shown, their decision and (if accepted) the reviewed IR.
      RecordReviewEvidence = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.evidence.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            checkpoint        = "review"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.review_evidence"
        TimeoutSeconds = 90
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "EvidenceFailed" }]
        Next           = "ReviewOutcome"
      }

      ReviewOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.review.result.status", StringEquals = "REVIEWED", Next = "ExecuteAgents" },
        ]
        Default = "ReviewRejected"
      }

      # Start the agents on AgentCore (infra/agents.tf) and wait for them: the runtime answers
      # the task token with the outcome (SendTaskSuccess), or SendTaskFailure (AgentRuntimeError)
      # after recording a failed outcome. It heartbeats every minute; no heartbeat for 10 minutes
      # means the session is gone.
      ExecuteAgents = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke.waitForTaskToken"
        Parameters = {
          FunctionName = aws_lambda_function.generation.arn
          Payload = {
            action            = "start"
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            "task_token.$"    = "$$.Task.Token"
          }
        }
        ResultPath       = "$.generation"
        HeartbeatSeconds = local.generation_heartbeat_seconds
        TimeoutSeconds   = local.generation_timeout_seconds
        Retry            = local.lambda_retry
        Catch = [
          # The runtime recorded a failed outcome: seal it and email it like any other ending.
          { ErrorEquals = ["AgentRuntimeError"], ResultPath = "$.error", Next = "RecordClosureEvidence" },
          { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "GenerationFailed" },
        ]
        Next = "JobOutcome"
      }

      JobOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.generation.status", StringEquals = "succeeded", Next = "PackageTerraform" },
        ]
        Default = "RecordClosureEvidence" # needs_attention or failed
      }

      # The registry gate (infra/registry_gate.tf): an independent check that the Terraform uses
      # only approved modules at pinned versions, then the zip and manifest. A failure turns the
      # job's outcome into needs_attention; a fault (not the Terraform's) fails the job.
      PackageTerraform = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.registry_gate.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.package"
        TimeoutSeconds = 150
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "PackageFailed" }]
        Next           = "GateOutcome"
      }

      GateOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.package.result.passed", BooleanEquals = true, Next = "RecordValidationEvidence" },
        ]
        Default = "RecordClosureEvidence" # the job now needs attention
      }

      # Seal the validated Terraform, its checks and plan, and the analyses behind it.
      RecordValidationEvidence = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.evidence.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            checkpoint        = "validation"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.generation_evidence"
        TimeoutSeconds = 90
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "EvidenceFailed" }]
        Next           = "CompleteGeneration"
      }

      # Seal the job report and the last checks of a job that didn't pass.
      RecordClosureEvidence = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.evidence.arn
          Payload = {
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
            checkpoint        = "closure"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.generation_evidence"
        TimeoutSeconds = 90
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "EvidenceFailed" }]
        Next           = "CompleteGeneration"
      }

      # Set GENERATED / NEEDS_ATTENTION / FAILED and email the outcome.
      CompleteGeneration = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.generation.arn
          Payload = {
            action            = "complete"
            "job_id.$"        = "$.job_id"
            "execution_arn.$" = "$.execution_arn"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.completion"
        TimeoutSeconds = 60
        Retry          = local.lambda_retry
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "GenerationFailed" }]
        Next           = "GenerationOutcome"
      }

      GenerationOutcome = {
        Type = "Choice"
        Choices = [
          { Variable = "$.completion.result.status", StringEquals = "GENERATED", Next = "Generated" },
          { Variable = "$.completion.result.status", StringEquals = "NEEDS_ATTENTION", Next = "NeedsAttention" },
        ]
        Default = "GenerationUnsuccessful"
      }

      # End state for now: the Terraform passed every check and the registry gate, and is
      # packaged. Approval comes later.
      Generated = { Type = "Succeed" }

      NeedsAttention = {
        Type  = "Fail"
        Error = "NeedsAttention"
        Cause = "The Terraform didn't pass every check; see the job's generation field and the email."
      }

      GenerationUnsuccessful = {
        Type  = "Fail"
        Error = "GenerationFailed"
        Cause = "The agents couldn't produce Terraform; see the job's generation field and the email."
      }

      ReviewRejected = {
        Type  = "Fail"
        Error = "ReviewRejected"
        Cause = "The engineer rejected the extracted architecture; see the job's review field."
      }

      # Nobody reviewed in time: the job is rejected with reason review_timeout. The condition
      # keeps this from overwriting a job another path has already moved on.
      MarkReviewTimedOut = {
        Type     = "Task"
        Resource = "arn:${data.aws_partition.current.partition}:states:::dynamodb:updateItem"
        Parameters = {
          TableName                = aws_dynamodb_table.jobs.name
          Key                      = { job_id = { "S.$" = "$.job_id" } }
          UpdateExpression         = "SET #s = :rejected, review = :review, updated_at = :now REMOVE review_task_token"
          ConditionExpression      = "execution_arn = :me AND #s = :awaiting"
          ExpressionAttributeNames = { "#s" = "status" }
          ExpressionAttributeValues = {
            ":rejected" = { S = "REJECTED" }
            ":awaiting" = { S = "AWAITING_REVIEW" }
            ":me"       = { "S.$" = "$.execution_arn" }
            ":now"      = { "S.$" = "$$.State.EnteredTime" }
            ":review" = {
              M = {
                decision    = { S = "timed_out" }
                reason      = { S = "review_timeout" }
                reviewed_at = { "S.$" = "$$.State.EnteredTime" }
              }
            }
          }
        }
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.mark_error", Next = "ReviewTimedOut" }]
        Next  = "ReviewTimedOut"
      }

      ReviewTimedOut = {
        Type  = "Fail"
        Error = "ReviewTimedOut"
        Cause = "No review was submitted before the review window closed."
      }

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
      ReviewFailed = {
        Type       = "Pass"
        Result     = { stage = "review", code = "internal_error" }
        ResultPath = "$.failed"
        Next       = "MarkFailed"
      }
      GenerationFailed = {
        Type       = "Pass"
        Result     = { stage = "generation", code = "internal_error" }
        ResultPath = "$.failed"
        Next       = "MarkFailed"
      }
      PackageFailed = {
        Type       = "Pass"
        Result     = { stage = "registry_gate", code = "internal_error" }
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
      aws_lambda_function.review.arn,
      "${aws_lambda_function.review.arn}:*",
      aws_lambda_function.generation.arn,
      "${aws_lambda_function.generation.arn}:*",
      aws_lambda_function.registry_gate.arn,
      "${aws_lambda_function.registry_gate.arn}:*",
    ]
  }

  # MarkFailed and MarkReviewTimedOut.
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
