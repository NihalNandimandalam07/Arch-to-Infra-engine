# Helpers for policies that read a Terraform plan (`terraform show -json tfplan`).
#
# Values that are only known at apply time (KMS key ARNs, bucket names in policies, VPC ids) are
# "unknown" in a plan: `after` has null and `after_unknown` has true. Terraform only marks a value
# unknown when the configuration gives it one, so `is_set` counts unknown values as set. A policy
# denies only what is known to be wrong; what it cannot check at plan time is a warning.
package a2i.lib

# Managed resources of a type that exist after the plan (created, updated, replaced or kept).
resources(type) := {rc |
	some rc in input.resource_changes
	rc.mode == "managed"
	rc.type == type
	rc.change.after != null
}

after(rc) := rc.change.after

unknown(rc) := object.get(rc.change, "after_unknown", {})

# The value of a top-level attribute is known and not null, or will be set at apply.
is_set(rc, key) if {
	after(rc)[key] != null
}

is_set(rc, key) if {
	unknown(rc)[key] == true
}

# "module.s3_assets" for module.s3_assets.aws_s3_bucket.this; "" for root-module resources.
module_of(rc) := object.get(rc, "module_address", "")

# The resources of a type in the same module as rc.
siblings(rc, type) := {s |
	some s in resources(type)
	module_of(s) == module_of(rc)
}

# The configuration of the module call that created rc ({} when it isn't in a module call).
module_call(rc) := call if {
	parts := split(module_of(rc), ".")
	count(parts) >= 2
	call := input.configuration.root_module.module_calls[parts[1]]
} else := {}

# The deployment environment, from the resource's tags (default_tags included).
environment(rc) := object.get(object.get(after(rc), "tags_all", {}), "Environment", "")

violation(id, rc, message) := {"policy": id, "resource": rc.address, "message": message}
