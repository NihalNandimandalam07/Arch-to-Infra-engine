# Multi-agent generation on Amazon Bedrock AgentCore Runtime (DESIGN.md §4 "Execute Multi-Agent
# Workflow", §8). The workflow's ExecuteAgents state calls the generation Lambda, which invokes
# this runtime with the job and a task token. The runtime (src/agents/runtime.py) runs the
# orchestrator and the four agents on the job's artifacts, validates each Terraform attempt in
# CodeBuild (infra/validation.tf), records the outcome on the job and answers the task token.
#
# Code deployment: the agents zip (scripts/build_agents.sh) is uploaded to the registry bucket
# under code/ with its hash in the key, so every code change is a new object and a new runtime
# version. Build the package first: scripts/build_agents.sh

locals {
  # AgentCore runtime names allow letters, digits and underscores only.
  agent_runtime_name = "${replace(var.name_prefix, "-", "_")}_generation_agents"
  agents_role_name   = "${var.name_prefix}-generation-agents-role"

  agent_runtime_env = merge(
    {
      JOBS_TABLE         = aws_dynamodb_table.jobs.name
      ARTIFACTS_BUCKET   = module.artifacts_bucket.id
      REGISTRY_BUCKET    = module.registry_bucket.id
      VALIDATION_PROJECT = aws_codebuild_project.validation.name
      TARGET_ACCOUNT_ID  = local.account_id
      KB_ID              = aws_bedrockagent_knowledge_base.modules.id
      HEARTBEAT_SECONDS  = "60"
      AWS_DEFAULT_REGION = var.region
    },
    var.generation_certificate_arn == "" ? {} : { CERTIFICATE_ARN = var.generation_certificate_arn },
    length(var.generation_alarm_topic_arns) == 0 ? {} : {
      ALARM_TOPIC_ARNS = join(",", var.generation_alarm_topic_arns)
    },
  )
}

data "archive_file" "agents" {
  type        = "zip"
  source_dir  = "${path.module}/../build/agents"
  output_path = "${path.module}/../build/agents.zip"
}

resource "aws_s3_object" "agents_code" {
  bucket = module.registry_bucket.id
  key    = "code/agents-${substr(data.archive_file.agents.output_sha256, 0, 16)}.zip"
  source = data.archive_file.agents.output_path
  # Not etag: S3 uploads a file this size in parts, and with KMS the ETag is never the file's MD5,
  # so an etag comparison always shows a change. source_hash is compared in state only.
  source_hash = data.archive_file.agents.output_base64sha256

  # A new key per build; the previous zip stays until the bucket's noncurrent rules or a cleanup.
  lifecycle {
    create_before_destroy = true
  }
}

# --- Role ---------------------------------------------------------------------------------------

data "aws_iam_policy_document" "agentcore_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:bedrock-agentcore:${var.region}:${local.account_id}:*"]
    }
  }
}

resource "aws_iam_role" "agents" {
  name               = local.agents_role_name
  description        = "AgentCore runtime of the generation agents: model calls, job artifacts, validation builds."
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

data "aws_iam_policy_document" "agents" {
  statement {
    sid       = "InvokeClaude"
    actions   = ["bedrock-mantle:CreateInference"]
    resources = ["arn:${data.aws_partition.current.partition}:bedrock-mantle:${var.region}:${local.account_id}:project/*"]
  }

  statement {
    sid       = "ModuleSearch"
    actions   = ["bedrock:Retrieve"]
    resources = [aws_bedrockagent_knowledge_base.modules.arn]
  }

  statement {
    sid     = "ReadCodeAndRegistry"
    actions = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [
      "${module.registry_bucket.arn}/${aws_s3_object.agents_code.key}",
      "${module.registry_bucket.arn}/registry/*",
    ]
  }

  # The agents read the reviewed IR and everything they and the validation builds wrote.
  statement {
    sid     = "ReadJobArtifacts"
    actions = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [for p in ["ir", "analysis", "terraform", "validation", "runs"] :
      "${module.artifacts_bucket.arn}/jobs/*/${p}/*"
    ]
  }

  # They write only their own outputs; never the diagram, the review or the validation reports.
  statement {
    sid     = "WriteJobArtifacts"
    actions = ["s3:PutObject"]
    resources = [
      "${module.artifacts_bucket.arn}/jobs/*/ir/enriched.json",
      "${module.artifacts_bucket.arn}/jobs/*/ir/history/*",
      "${module.artifacts_bucket.arn}/jobs/*/analysis/*",
      "${module.artifacts_bucket.arn}/jobs/*/terraform/*",
      "${module.artifacts_bucket.arn}/jobs/*/runs/*",
    ]
  }

  statement {
    sid       = "ListJobArtifacts"
    actions   = ["s3:ListBucket"]
    resources = [module.artifacts_bucket.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["jobs/*"]
    }
  }

  statement {
    sid       = "ValidationBuilds"
    actions   = ["codebuild:StartBuild", "codebuild:BatchGetBuilds", "codebuild:StopBuild"]
    resources = [aws_codebuild_project.validation.arn]
  }

  statement {
    sid       = "JobRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.jobs.arn]
  }

  # Task tokens aren't tied to a resource ARN, so these take "*" (as the API's SendTaskSuccess).
  statement {
    sid       = "AnswerWorkflow"
    actions   = ["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"]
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

  # AgentCore writes the runtime's logs to /aws/bedrock-agentcore/runtimes/<id>-<endpoint>.
  statement {
    sid = "Logs"
    actions = [
      "logs:CreateLogGroup",
      "logs:CreateLogStream",
      "logs:PutLogEvents",
      "logs:DescribeLogStreams",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:logs:${var.region}:${local.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*",
    ]
  }

  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["arn:${data.aws_partition.current.partition}:logs:${var.region}:${local.account_id}:log-group:*"]
  }
}

resource "aws_iam_role_policy" "agents" {
  name   = "${local.agents_role_name}-policy"
  role   = aws_iam_role.agents.id
  policy = data.aws_iam_policy_document.agents.json
}

# --- Runtime ------------------------------------------------------------------------------------

resource "aws_bedrockagentcore_agent_runtime" "generation" {
  agent_runtime_name = local.agent_runtime_name
  description        = "Orchestrator and the four generation agents (architecture, requirements, standards, generation)."
  role_arn           = aws_iam_role.agents.arn

  agent_runtime_artifact {
    code_configuration {
      entry_point = ["main.py"]
      runtime     = "PYTHON_3_12"

      code {
        s3 {
          bucket     = module.registry_bucket.id
          prefix     = aws_s3_object.agents_code.key
          version_id = aws_s3_object.agents_code.version_id
        }
      }
    }
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  # A session lives while the job runs (it reports HealthyBusy); max_lifetime caps a stuck one.
  lifecycle_configuration {
    idle_runtime_session_timeout = 900
    max_lifetime                 = 28800
  }

  environment_variables = local.agent_runtime_env

  depends_on = [aws_iam_role_policy.agents]
}
