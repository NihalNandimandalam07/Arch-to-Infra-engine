# METADATA
# title: Buckets refuse requests without TLS
# description: >-
#   Every S3 bucket has a bucket policy that denies any request made without TLS
#   (aws:SecureTransport = false).
# custom:
#   id: S3-003
#   severity: medium
#   ir_types: [s3_bucket]
#   terraform_types: [aws_s3_bucket, aws_s3_bucket_policy]
#   satisfied_by: module
#   remediation: >-
#     storage-s3's bucket policy always has the DenyInsecureTransport statement. A bucket outside
#     the approved module needs a policy with a Deny on aws:SecureTransport false.
package a2i.policies.s3_003

import data.a2i.lib

# The policy text is only known at apply (it names the bucket), so this reads the module's
# configuration: an aws_iam_policy_document with the deny-without-TLS statement.
denies_insecure_transport(rc) if {
	some doc in object.get(object.get(lib.module_call(rc), "module", {}), "resources", [])
	doc.type == "aws_iam_policy_document"
	some statement in object.get(doc.expressions, "statement", [])
	statement.effect.constant_value == "Deny"
	some condition in object.get(statement, "condition", [])
	condition.test.constant_value == "Bool"
	condition.variable.constant_value == "aws:SecureTransport"
	condition.values.constant_value == ["false"]
}

deny contains v if {
	some bucket in lib.resources("aws_s3_bucket")
	count(lib.siblings(bucket, "aws_s3_bucket_policy")) == 0
	v := lib.violation("S3-003", bucket, "the bucket has no bucket policy, so plain HTTP is allowed")
}

deny contains v if {
	some bucket in lib.resources("aws_s3_bucket")
	count(lib.siblings(bucket, "aws_s3_bucket_policy")) > 0
	not denies_insecure_transport(bucket)
	v := lib.violation("S3-003", bucket, "the bucket policy doesn't deny requests without TLS")
}
