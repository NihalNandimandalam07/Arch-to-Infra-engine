# METADATA
# title: Internet ingress only on ports 80 and 443
# description: >-
#   Traffic from anywhere on the internet (0.0.0.0/0 or ::/0) may only reach TCP 80 or 443,
#   one port per rule. Everything else must come from a known security group or network.
# custom:
#   id: NET-001
#   severity: critical
#   ir_types: [security_group]
#   terraform_types: [aws_vpc_security_group_ingress_rule, aws_security_group, aws_security_group_rule]
#   satisfied_by: module
#   remediation: >-
#     security-sg refuses 0.0.0.0/0 ingress except TCP 80/443 on an internet-facing group. Open
#     other ports only from another security group (from_resource in the IR).
package a2i.policies.net_001

import data.a2i.lib

anywhere := {"0.0.0.0/0", "::/0"}

# Plans hold null for an unset list.
as_list(x) := x if is_array(x)

else := []

web_port(rule) if {
	lower(rule.protocol) in {"tcp", "6"}
	rule.from_port == rule.to_port
	rule.from_port in {80, 443}
}

# Every ingress rule open to the internet, from the three ways Terraform can express one.
open_rules contains [rc, {"protocol": a.ip_protocol, "from_port": a.from_port, "to_port": a.to_port}] if {
	some rc in lib.resources("aws_vpc_security_group_ingress_rule")
	a := lib.after(rc)
	some cidr in [object.get(a, "cidr_ipv4", null), object.get(a, "cidr_ipv6", null)]
	cidr in anywhere
}

open_rules contains [rc, {"protocol": a.protocol, "from_port": a.from_port, "to_port": a.to_port}] if {
	some rc in lib.resources("aws_security_group_rule")
	a := lib.after(rc)
	a.type == "ingress"
	some cidr in array.concat(as_list(object.get(a, "cidr_blocks", [])), as_list(object.get(a, "ipv6_cidr_blocks", [])))
	cidr in anywhere
}

open_rules contains [rc, {"protocol": r.protocol, "from_port": r.from_port, "to_port": r.to_port}] if {
	some rc in lib.resources("aws_security_group")
	some r in as_list(object.get(lib.after(rc), "ingress", []))
	some cidr in array.concat(as_list(object.get(r, "cidr_blocks", [])), as_list(object.get(r, "ipv6_cidr_blocks", [])))
	cidr in anywhere
}

deny contains v if {
	some [rc, rule] in open_rules
	not web_port(rule)
	v := lib.violation("NET-001", rc, sprintf(
		"internet ingress on %v %v-%v; only TCP 80 or 443 is allowed",
		[rule.protocol, rule.from_port, rule.to_port],
	))
}
