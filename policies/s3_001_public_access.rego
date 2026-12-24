# METADATA
# title: Buckets block all public access
# description: >-
#   Every S3 bucket has a public access block with all four settings on, so no ACL or bucket
#   policy can make it or its objects public.
# custom:
#   id: S3-001
#   severity: critical
#   ir_types: [s3_bucket]
#   terraform_types: [aws_s3_bucket, aws_s3_bucket_public_access_block]
#   satisfied_by: module
#   remediation: >-
#     storage-s3 always creates the block with every setting on. A bucket outside the approved
#     module must add aws_s3_bucket_public_access_block with all four settings true.
package a2i.policies.s3_001

import data.a2i.lib

settings := ["block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"]

deny contains v if {
	some bucket in lib.resources("aws_s3_bucket")
	count(lib.siblings(bucket, "aws_s3_bucket_public_access_block")) == 0
	v := lib.violation("S3-001", bucket, "the bucket has no public access block")
}

deny contains v if {
	some block in lib.resources("aws_s3_bucket_public_access_block")
	some setting in settings
	lib.after(block)[setting] != true
	v := lib.violation("S3-001", block, sprintf("%s is not true", [setting]))
}
