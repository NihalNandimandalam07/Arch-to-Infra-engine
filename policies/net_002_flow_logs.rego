# METADATA
# title: Every VPC has flow logs
# description: >-
#   Every VPC records all its traffic (accepted and rejected) with VPC Flow Logs, so network
#   activity can be investigated.
# custom:
#   id: NET-002
#   severity: medium
#   ir_types: [vpc]
#   terraform_types: [aws_vpc, aws_flow_log]
#   satisfied_by: module
#   remediation: >-
#     network-vpc always creates flow logs for all traffic, to a KMS-encrypted log group. Give
#     the VPC a logs key (a kms_key that encrypts the VPC in the IR).
package a2i.policies.net_002

import data.a2i.lib

deny contains v if {
	some vpc in lib.resources("aws_vpc")
	count(lib.siblings(vpc, "aws_flow_log")) == 0
	v := lib.violation("NET-002", vpc, "the VPC has no flow logs")
}

deny contains v if {
	some flow in lib.resources("aws_flow_log")
	lib.after(flow).traffic_type != "ALL"
	v := lib.violation("NET-002", flow, sprintf(
		"flow logs record %v traffic only; ALL is required",
		[lib.after(flow).traffic_type],
	))
}
