# METADATA
# title: Databases keep backups and are protected from deletion
# description: >-
#   Every RDS instance keeps automated backups for at least 7 days. Deletion protection is
#   required in prod and expected elsewhere (a warning outside prod).
# custom:
#   id: RDS-003
#   severity: medium
#   ir_types: [rds_instance]
#   terraform_types: [aws_db_instance]
#   satisfied_by: module
#   remediation: >-
#     data-rds keeps backups 7 days by default (1-35 allowed) and turns deletion protection on
#     by default, forced in prod. Don't lower backup_retention_days below 7.
package a2i.policies.rds_003

import data.a2i.lib

deny contains v if {
	some db in lib.resources("aws_db_instance")
	lib.after(db).backup_retention_period < 7
	v := lib.violation("RDS-003", db, sprintf(
		"backups are kept %d days; at least 7 are required",
		[lib.after(db).backup_retention_period],
	))
}

deny contains v if {
	some db in lib.resources("aws_db_instance")
	lib.environment(db) == "prod"
	lib.after(db).deletion_protection != true
	v := lib.violation("RDS-003", db, "deletion protection is off in prod")
}

warn contains v if {
	some db in lib.resources("aws_db_instance")
	lib.environment(db) != "prod"
	lib.after(db).deletion_protection != true
	v := lib.violation("RDS-003", db, "deletion protection is off")
}
