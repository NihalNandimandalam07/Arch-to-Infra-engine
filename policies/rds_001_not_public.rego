# METADATA
# title: Databases are never publicly accessible
# description: >-
#   No RDS instance has a public endpoint. Databases live in private data subnets and are
#   reached only through their security group.
# custom:
#   id: RDS-001
#   severity: critical
#   ir_types: [rds_instance]
#   terraform_types: [aws_db_instance]
#   satisfied_by: module
#   remediation: >-
#     data-rds always sets publicly_accessible = false and places the database in the private
#     data subnets. A database drawn in a public subnet is an architecture risk to raise, not
#     something to fix silently.
package a2i.policies.rds_001

import data.a2i.lib

deny contains v if {
	some db in lib.resources("aws_db_instance")
	lib.after(db).publicly_accessible == true
	v := lib.violation("RDS-001", db, "publicly_accessible is true")
}

warn contains v if {
	some db in lib.resources("aws_db_instance")
	lib.unknown(db).publicly_accessible == true
	v := lib.violation("RDS-001", db, "publicly_accessible can't be checked at plan time")
}
