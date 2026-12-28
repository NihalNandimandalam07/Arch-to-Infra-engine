# Terraform validation in CodeBuild (DESIGN.md §11). The orchestrator's validate_terraform tool
# starts one build per attempt (src/validation/client.py); the build runs `python -m
# validation.run` (fmt/init/validate, plan, the OPA policies) and writes its reports to
# jobs/<id>/validation/attempt-<n>/.
#
# The build role is the read-only "plan role": AWS ReadOnlyAccess (terraform plan reads the
# account), plus decrypting the engine's buckets (registry modules, the job's Terraform) and
# writing only the validation reports. It can't create, change or delete anything in AWS.
# Source: the agents zip (infra/agents.tf), so the checks are the same code as the agents.

locals {
  validation_project_name = "${var.name_prefix}-validation"
}

data "aws_iam_policy_document" "codebuild_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "validation" {
  name               = "${local.validation_project_name}-plan-role"
  description        = "Read-only plan role of the validation builds: terraform plan, policies, reports."
  assume_role_policy = data.aws_iam_policy_document.codebuild_assume.json
}

resource "aws_iam_role_policy_attachment" "validation_read_only" {
  role       = aws_iam_role.validation.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/ReadOnlyAccess"
}

data "aws_iam_policy_document" "validation" {
  statement {
    sid       = "ReadSource"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.registry_bucket.arn}/${aws_s3_object.agents_code.key}"]
  }

  statement {
    sid       = "ReadGeneratedTerraform"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/terraform/*"]
  }

  statement {
    sid       = "ListGeneratedTerraform"
    actions   = ["s3:ListBucket"]
    resources = [module.artifacts_bucket.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["jobs/*/terraform/*"]
    }
  }

  # The only write: the reports of the attempt being checked.
  statement {
    sid       = "WriteValidationReports"
    actions   = ["s3:PutObject"]
    resources = ["${module.artifacts_bucket.arn}/jobs/*/validation/*"]
  }

  # Registry modules (terraform init) and the job's files are encrypted with the engine key.
  # Only through S3, and only for those two buckets (bucket keys: the context is the bucket).
  statement {
    sid       = "EngineKeyViaS3"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com"]
    }

    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values = [
        module.registry_bucket.arn,
        "${module.registry_bucket.arn}/*",
        module.artifacts_bucket.arn,
        "${module.artifacts_bucket.arn}/*",
      ]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.validation.arn}:*"]
  }
}

resource "aws_iam_role_policy" "validation" {
  name   = "${local.validation_project_name}-policy"
  role   = aws_iam_role.validation.id
  policy = data.aws_iam_policy_document.validation.json
}

resource "aws_cloudwatch_log_group" "validation" {
  name              = "/aws/codebuild/${local.validation_project_name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.engine.arn
}

resource "aws_codebuild_project" "validation" {
  name                   = local.validation_project_name
  description            = "Validates one attempt of a job's generated Terraform: fmt, init, validate, plan, OPA policies."
  service_role           = aws_iam_role.validation.arn
  build_timeout          = 30 # minutes; the client stops waiting after the same time
  queued_timeout         = 30
  concurrent_build_limit = 3

  source {
    type      = "S3"
    location  = "${module.registry_bucket.id}/${aws_s3_object.agents_code.key}"
    buildspec = file("${path.module}/buildspec/validation.yml")
  }

  artifacts {
    type = "NO_ARTIFACTS" # the build writes its reports to S3 itself
  }

  environment {
    type                        = "ARM_CONTAINER"
    compute_type                = "BUILD_GENERAL1_SMALL"
    image                       = "aws/codebuild/amazonlinux-aarch64-standard:3.0"
    image_pull_credentials_type = "CODEBUILD"

    environment_variable {
      name  = "ARTIFACTS_BUCKET"
      value = module.artifacts_bucket.id
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.validation.name
    }
  }

  depends_on = [aws_iam_role_policy.validation, aws_iam_role_policy_attachment.validation_read_only]
}
