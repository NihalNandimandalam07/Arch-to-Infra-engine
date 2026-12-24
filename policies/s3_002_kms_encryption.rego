# METADATA
# title: Buckets are encrypted with a KMS key
# description: >-
#   Every S3 bucket has default encryption with a customer-managed KMS key. Only a log bucket
#   (one the approved module was asked to receive AWS log delivery for) may use SSE-S3, because
#   load balancer and S3 access-log delivery require it.
# custom:
#   id: S3-002
#   severity: high
#   ir_types: [s3_bucket]
#   terraform_types: [aws_s3_bucket, aws_s3_bucket_server_side_encryption_configuration]
#   satisfied_by: module
#   remediation: >-
#     storage-s3 encrypts with the workload's KMS key (kms_key_arn), or SSE-S3 for a log
#     bucket. Give the bucket a KMS key; use log_delivery only for a real logs bucket.
package a2i.policies.s3_002

import data.a2i.lib

kms_algorithms := {"aws:kms", "aws:kms:dsse"}

defaults(sse) := [d |
	some rule in object.get(lib.after(sse), "rule", [])
	some d in object.get(rule, "apply_server_side_encryption_by_default", [])
]

unknown_defaults(sse) := [d |
	some rule in object.get(lib.unknown(sse), "rule", [])
	some d in object.get(rule, "apply_server_side_encryption_by_default", [])
]

# Encrypted with KMS: the algorithm is known to be KMS, or the KMS key is set at apply.
uses_kms(sse) if {
	some d in defaults(sse)
	d.sse_algorithm in kms_algorithms
}

uses_kms(sse) if {
	some d in unknown_defaults(sse)
	d.kms_master_key_id == true
}

uses_sse_s3(sse) if {
	some d in defaults(sse)
	d.sse_algorithm == "AES256"
}

log_bucket(rc) if {
	object.get(object.get(lib.module_call(rc), "expressions", {}), "log_delivery", null) != null
}

deny contains v if {
	some bucket in lib.resources("aws_s3_bucket")
	count(lib.siblings(bucket, "aws_s3_bucket_server_side_encryption_configuration")) == 0
	v := lib.violation("S3-002", bucket, "the bucket has no default encryption configuration")
}

deny contains v if {
	some sse in lib.resources("aws_s3_bucket_server_side_encryption_configuration")
	uses_sse_s3(sse)
	not log_bucket(sse)
	v := lib.violation("S3-002", sse, "SSE-S3 (AES256) is allowed only for a log bucket; use a KMS key")
}

warn contains v if {
	some sse in lib.resources("aws_s3_bucket_server_side_encryption_configuration")
	not uses_kms(sse)
	not uses_sse_s3(sse)
	v := lib.violation("S3-002", sse, "the encryption algorithm can't be checked at plan time")
}
