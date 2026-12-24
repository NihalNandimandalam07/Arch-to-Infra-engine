# METADATA
# title: Servers require IMDSv2
# description: >-
#   Every server (launch template or instance) requires IMDSv2 session tokens for the instance
#   metadata service, so stolen requests (SSRF) can't read instance credentials.
# custom:
#   id: EC2-001
#   severity: high
#   ir_types: [ec2_instance, autoscaling_group]
#   terraform_types: [aws_launch_template, aws_instance]
#   satisfied_by: module
#   remediation: >-
#     compute-asg and compute-ec2 always set http_tokens = "required" with a hop limit of 1.
package a2i.policies.ec2_001

import data.a2i.lib

server_types := ["aws_launch_template", "aws_instance"]

tokens_required(rc) if {
	some options in object.get(lib.after(rc), "metadata_options", [])
	options.http_tokens == "required"
}

deny contains v if {
	some type in server_types
	some server in lib.resources(type)
	not tokens_required(server)
	v := lib.violation("EC2-001", server, "IMDSv2 is not required (metadata_options.http_tokens)")
}
