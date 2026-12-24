# METADATA
# title: Load balancers serve HTTPS only
# description: >-
#   Application load balancer listeners use HTTPS with a TLS 1.2+ security policy (TLS 1.3
#   policies preferred). An HTTP listener may only redirect to HTTPS.
# custom:
#   id: ALB-001
#   severity: high
#   ir_types: [alb]
#   terraform_types: [aws_lb_listener]
#   satisfied_by: module
#   remediation: >-
#     network-alb only creates an HTTPS listener with a TLS 1.3 policy, and port 80 only as a
#     redirect. It needs an ACM certificate (certificate_arn).
package a2i.policies.alb_001

import data.a2i.lib

modern_policy(name) if startswith(name, "ELBSecurityPolicy-TLS13-")

modern_policy(name) if startswith(name, "ELBSecurityPolicy-TLS-1-2")

modern_policy(name) if startswith(name, "ELBSecurityPolicy-FS-1-2")

redirects_to_https(listener) if {
	some action in lib.after(listener).default_action
	action.type == "redirect"
	some redirect in action.redirect
	redirect.protocol == "HTTPS"
}

deny contains v if {
	some listener in lib.resources("aws_lb_listener")
	lib.after(listener).protocol == "HTTPS"
	policy := object.get(lib.after(listener), "ssl_policy", null)
	policy != null
	not modern_policy(policy)
	v := lib.violation("ALB-001", listener, sprintf("TLS policy %v allows versions older than TLS 1.2", [policy]))
}

deny contains v if {
	some listener in lib.resources("aws_lb_listener")
	lib.after(listener).protocol == "HTTP"
	not redirects_to_https(listener)
	v := lib.violation("ALB-001", listener, "an HTTP listener must only redirect to HTTPS")
}

warn contains v if {
	some listener in lib.resources("aws_lb_listener")
	lib.after(listener).protocol == "HTTPS"
	object.get(lib.after(listener), "ssl_policy", null) == null
	v := lib.violation("ALB-001", listener, "the TLS policy can't be checked at plan time")
}
