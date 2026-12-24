# METADATA
# title: Log groups are encrypted and expire
# description: >-
#   Every CloudWatch log group is encrypted with a customer-managed KMS key and has a retention
#   period (logs are never kept forever, and never kept less than 90 days).
# custom:
#   id: LOG-001
#   severity: medium
#   ir_types: [cloudwatch_log_group, vpc, rds_instance]
#   terraform_types: [aws_cloudwatch_log_group]
#   satisfied_by: module
#   remediation: >-
#     obs-cloudwatch, network-vpc (flow logs) and data-rds (database logs) always set a KMS key
#     and a retention of at least 90 days. Give the log groups a logs key in the IR.
package a2i.policies.log_001

import data.a2i.lib

deny contains v if {
	some group in lib.resources("aws_cloudwatch_log_group")
	not lib.is_set(group, "kms_key_id")
	v := lib.violation("LOG-001", group, "the log group is not encrypted with a KMS key")
}

deny contains v if {
	some group in lib.resources("aws_cloudwatch_log_group")
	object.get(lib.after(group), "retention_in_days", 0) == 0
	v := lib.violation("LOG-001", group, "the log group has no retention (logs are kept forever)")
}

deny contains v if {
	some group in lib.resources("aws_cloudwatch_log_group")
	days := object.get(lib.after(group), "retention_in_days", 0)
	days > 0
	days < 90
	v := lib.violation("LOG-001", group, sprintf("logs are kept %d days; at least 90 are required", [days]))
}
