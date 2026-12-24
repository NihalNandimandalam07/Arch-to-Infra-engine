# METADATA
# title: Servers get no public IP addresses
# description: >-
#   No server gets a public IP address, and no subnet hands them out automatically. Servers are
#   reached through their load balancer or Session Manager.
# custom:
#   id: EC2-002
#   severity: high
#   ir_types: [ec2_instance, autoscaling_group, subnet]
#   terraform_types: [aws_launch_template, aws_instance, aws_subnet]
#   satisfied_by: module
#   remediation: >-
#     compute-asg and compute-ec2 never associate public IPs and network-vpc subnets never map
#     them on launch. A server drawn in a public subnet is an architecture risk to raise.
package a2i.policies.ec2_002

import data.a2i.lib

# Launch templates store this as a string ("true" / "false").
deny contains v if {
	some template in lib.resources("aws_launch_template")
	some nic in object.get(lib.after(template), "network_interfaces", [])
	nic.associate_public_ip_address in {"true", true}
	v := lib.violation("EC2-002", template, "the network interface associates a public IP address")
}

deny contains v if {
	some instance in lib.resources("aws_instance")
	lib.after(instance).associate_public_ip_address == true
	v := lib.violation("EC2-002", instance, "the instance associates a public IP address")
}

deny contains v if {
	some subnet in lib.resources("aws_subnet")
	lib.after(subnet).map_public_ip_on_launch == true
	v := lib.violation("EC2-002", subnet, "the subnet assigns public IP addresses on launch")
}
