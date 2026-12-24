# METADATA
# title: Server disks are encrypted
# description: >-
#   Every server's root volume is encrypted (with the workload's customer-managed key in the
#   approved modules).
# custom:
#   id: EC2-003
#   severity: high
#   ir_types: [ec2_instance, autoscaling_group]
#   terraform_types: [aws_launch_template, aws_instance]
#   satisfied_by: module
#   remediation: >-
#     compute-asg and compute-ec2 always encrypt the gp3 root volume with kms_key_arn. Give the
#     servers a KMS key (a kms_key that encrypts them in the IR).
package a2i.policies.ec2_003

import data.a2i.lib

# Launch templates store `encrypted` as a string ("true" / "false").
volumes(template) := [ebs |
	some mapping in object.get(lib.after(template), "block_device_mappings", [])
	some ebs in object.get(mapping, "ebs", [])
]

deny contains v if {
	some template in lib.resources("aws_launch_template")
	count(volumes(template)) == 0
	v := lib.violation("EC2-003", template, "no root volume is defined, so encryption isn't set")
}

deny contains v if {
	some template in lib.resources("aws_launch_template")
	some ebs in volumes(template)
	not ebs.encrypted in {"true", true}
	v := lib.violation("EC2-003", template, "a volume is not encrypted")
}

deny contains v if {
	some instance in lib.resources("aws_instance")
	some root in object.get(lib.after(instance), "root_block_device", [])
	root.encrypted != true
	v := lib.violation("EC2-003", instance, "the root volume is not encrypted")
}
