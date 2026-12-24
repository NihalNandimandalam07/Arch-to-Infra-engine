# METADATA
# title: Database storage is encrypted with a KMS key
# description: >-
#   Every RDS instance has storage encryption on, with a customer-managed KMS key.
# custom:
#   id: RDS-002
#   severity: high
#   ir_types: [rds_instance]
#   terraform_types: [aws_db_instance]
#   satisfied_by: module
#   remediation: >-
#     data-rds requires kms_key_arn and always encrypts storage, snapshots and Performance
#     Insights with it. Give the database a KMS key (a kms_key that encrypts it in the IR).
package a2i.policies.rds_002

import data.a2i.lib

deny contains v if {
	some db in lib.resources("aws_db_instance")
	lib.after(db).storage_encrypted != true
	v := lib.violation("RDS-002", db, "storage_encrypted is not true")
}

deny contains v if {
	some db in lib.resources("aws_db_instance")
	not lib.is_set(db, "kms_key_id")
	v := lib.violation("RDS-002", db, "no customer-managed KMS key (kms_key_id) is set")
}
