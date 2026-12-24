# METADATA
# title: Prod databases are Multi-AZ
# description: >-
#   In prod, every RDS instance runs Multi-AZ, so losing one availability zone doesn't take the
#   database down. Outside prod it is optional.
# custom:
#   id: RDS-004
#   severity: high
#   ir_types: [rds_instance]
#   terraform_types: [aws_db_instance]
#   satisfied_by: module
#   remediation: >-
#     The database tool sets multi_az in prod and data-rds refuses prod without it. The data
#     tier needs subnets in at least two zones.
package a2i.policies.rds_004

import data.a2i.lib

deny contains v if {
	some db in lib.resources("aws_db_instance")
	lib.environment(db) == "prod"
	lib.after(db).multi_az != true
	v := lib.violation("RDS-004", db, "the prod database is not Multi-AZ")
}
