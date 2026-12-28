output "engine_kms_key_arn" {
  description = "ARN of the engine KMS key."
  value       = aws_kms_key.engine.arn
}

output "engine_kms_alias" {
  description = "Alias of the engine KMS key."
  value       = aws_kms_alias.engine.name
}

output "artifacts_bucket_name" {
  description = "Bucket for per-job working files."
  value       = module.artifacts_bucket.id
}

output "artifacts_bucket_arn" {
  description = "ARN of the artifacts bucket."
  value       = module.artifacts_bucket.arn
}

output "evidence_bucket_name" {
  description = "Object Lock bucket for the per-job audit trail."
  value       = module.evidence_bucket.id
}

output "evidence_bucket_arn" {
  description = "ARN of the evidence bucket."
  value       = module.evidence_bucket.arn
}

output "jobs_table_name" {
  description = "DynamoDB table holding job records."
  value       = aws_dynamodb_table.jobs.name
}

output "api_url" {
  description = "Base URL of the engine API (IAM/SigV4 auth)."
  value       = aws_api_gateway_stage.v1.invoke_url
}

output "workflow_arn" {
  description = "ARN of the job workflow (Step Functions)."
  value       = aws_sfn_state_machine.workflow.arn
}

output "ingest_function_name" {
  description = "Name of the Ingest Lambda."
  value       = aws_lambda_function.ingest.function_name
}

output "evidence_function_name" {
  description = "Name of the evidence recorder Lambda (the only writer to the evidence bucket)."
  value       = aws_lambda_function.evidence.function_name
}

output "extraction_function_name" {
  description = "Name of the extraction Lambda."
  value       = aws_lambda_function.extraction.function_name
}

output "diagram_guardrail" {
  description = "Bedrock Guardrail (id and version) that screens diagram text for prompt attacks."
  value       = "${aws_bedrock_guardrail.diagram_text.guardrail_id}:${aws_bedrock_guardrail_version.diagram_text.version}"
}

output "review_function_name" {
  description = "Name of the Review IR Lambda (review email, task token, applying the review)."
  value       = aws_lambda_function.review.function_name
}

output "notifications_topic_arn" {
  description = "SNS topic for review (and later approval) emails."
  value       = aws_sns_topic.notifications.arn
}

output "notification_subscriptions" {
  description = "Email subscriptions; each stays 'pending confirmation' until its owner confirms."
  value       = { for email, s in aws_sns_topic_subscription.email : email => s.arn }
}

output "agent_runtime_arn" {
  description = "ARN of the AgentCore runtime that runs the generation agents."
  value       = aws_bedrockagentcore_agent_runtime.generation.agent_runtime_arn
}

output "validation_project_name" {
  description = "CodeBuild project that validates each Terraform attempt."
  value       = aws_codebuild_project.validation.name
}
