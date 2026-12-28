variable "region" {
  description = "AWS region for the engine."
  type        = string
  default     = "us-east-1"
}

variable "allowed_account_ids" {
  description = "AWS account IDs this stack may be applied to."
  type        = list(string)

  validation {
    condition     = length(var.allowed_account_ids) > 0 && alltrue([for id in var.allowed_account_ids : can(regex("^[0-9]{12}$", id))])
    error_message = "allowed_account_ids must contain at least one 12-digit AWS account ID."
  }
}

variable "name_prefix" {
  description = "Prefix for the engine's own resource names (DESIGN.md §16.3)."
  type        = string
  default     = "a2i"

  validation {
    condition     = can(regex("^[a-z][a-z0-9]*(-[a-z0-9]+)*$", var.name_prefix)) && length(var.name_prefix) <= 12
    error_message = "name_prefix must be up to 12 chars: lowercase letters, digits and single hyphens, starting with a letter."
  }
}

variable "artifacts_expiration_days" {
  description = "Days to keep working files (diagrams, IRs, generated Terraform, reports) in the artifacts bucket. Evidence copies are kept separately."
  type        = number
  default     = 90

  validation {
    condition     = var.artifacts_expiration_days >= 7
    error_message = "Keep artifacts for at least 7 days."
  }
}

variable "evidence_lock_mode" {
  description = "Object Lock mode for the evidence bucket. GOVERNANCE can be bypassed by privileged admins (PoC); COMPLIANCE cannot be bypassed by anyone, including root."
  type        = string
  default     = "GOVERNANCE"

  validation {
    condition     = contains(["GOVERNANCE", "COMPLIANCE"], var.evidence_lock_mode)
    error_message = "evidence_lock_mode must be GOVERNANCE or COMPLIANCE."
  }
}

variable "evidence_retention_days" {
  description = "Default Object Lock retention for evidence objects."
  type        = number
  default     = 90

  validation {
    condition     = var.evidence_retention_days >= 1
    error_message = "evidence_retention_days must be at least 1."
  }
}

variable "tags" {
  description = "Extra tags applied to all resources."
  type        = map(string)
  default     = {}
}

variable "log_retention_days" {
  description = "Retention for the engine's CloudWatch log groups."
  type        = number
  default     = 30
}

variable "manage_apigw_logging_role" {
  description = "Create the account-wide API Gateway CloudWatch logging role. Set false if the account already has one."
  type        = bool
  default     = true
}

variable "diagram_max_long_edge" {
  description = "Longest side, in pixels, of the normalised PNG sent to the model. Larger keeps small text readable but costs more tokens."
  type        = number
  default     = 1568

  validation {
    condition     = var.diagram_max_long_edge >= 512 && var.diagram_max_long_edge <= 8000
    error_message = "diagram_max_long_edge must be between 512 and 8000."
  }
}

variable "extraction_model_id" {
  description = "Claude model for diagram extraction, as a Bedrock (bedrock-mantle) model ID. Must be allowed by the organisation's SCP (DESIGN.md D9)."
  type        = string
  default     = "anthropic.claude-sonnet-5"
}

variable "extraction_effort" {
  description = "Effort level for the extraction call: low, medium, high, xhigh or max. Higher reads diagrams more carefully but costs more tokens and time."
  type        = string
  default     = "high"

  validation {
    condition     = contains(["low", "medium", "high", "xhigh", "max"], var.extraction_effort)
    error_message = "extraction_effort must be low, medium, high, xhigh or max."
  }
}

variable "notification_emails" {
  description = "Email addresses subscribed to review (and later approval) notifications. Each must confirm the subscription from the email AWS sends. Keep real addresses in terraform.tfvars (gitignored)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for e in var.notification_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "notification_emails must be email addresses."
  }
}

variable "review_timeout_days" {
  description = "Days an extracted IR waits for an engineer's review before the job is rejected (review_timeout)."
  type        = number
  default     = 7

  validation {
    condition     = var.review_timeout_days >= 1 && var.review_timeout_days <= 30 && floor(var.review_timeout_days) == var.review_timeout_days
    error_message = "review_timeout_days must be a whole number from 1 to 30."
  }
}

variable "generation_timeout_hours" {
  description = "Hours the workflow waits for the agents (all agents plus up to three CodeBuild validations) before the job fails. Below the AgentCore session's 8-hour lifetime."
  type        = number
  default     = 4

  validation {
    condition     = var.generation_timeout_hours >= 1 && var.generation_timeout_hours <= 7 && floor(var.generation_timeout_hours) == var.generation_timeout_hours
    error_message = "generation_timeout_hours must be a whole number from 1 to 7."
  }
}

variable "generation_certificate_arn" {
  description = "ACM certificate ARN the generated Terraform uses for HTTPS listeners. Empty: a placeholder in the plan, and the job report says one is needed."
  type        = string
  default     = ""

  validation {
    condition     = var.generation_certificate_arn == "" || can(regex("^arn:aws[a-z-]*:acm:[a-z0-9-]+:[0-9]{12}:certificate/[0-9a-f-]+$", var.generation_certificate_arn))
    error_message = "generation_certificate_arn must be an ACM certificate ARN or empty."
  }
}

variable "generation_alarm_topic_arns" {
  description = "SNS topic ARNs the generated CloudWatch alarms notify. Empty: the alarms have no actions, and the job report says so."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for t in var.generation_alarm_topic_arns : can(regex("^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]+$", t))])
    error_message = "generation_alarm_topic_arns must be SNS topic ARNs."
  }
}
