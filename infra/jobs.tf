# Job records (DESIGN.md §13): status, deployment parameters, attempts, task tokens, decision.

resource "aws_dynamodb_table" "jobs" {
  name         = "${var.name_prefix}-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "job_id"

  attribute {
    name = "job_id"
    type = "S"
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.engine.arn
  }

  point_in_time_recovery {
    enabled = true
  }

  # Job records are part of the audit trail; turn this off explicitly before a deliberate teardown.
  deletion_protection_enabled = true
}
