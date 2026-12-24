# METADATA
# title: Resources carry the mandatory tags
# description: >-
#   Every taggable resource carries the mandatory tags from config/naming.yaml (default tags
#   included), so cost, ownership and the generating job can always be traced.
# custom:
#   id: TAG-001
#   severity: low
#   ir_types: []
#   applies_to_all: true
#   terraform_types: ["*"]
#   satisfied_by: module
#   remediation: >-
#     The Assembly tool sets the mandatory tags as provider default_tags, and every approved
#     module tags its resources. Supply deployment.owner and a CostCenter tag in the request.
package a2i.policies.tag_001

import data.a2i.lib

required := ["Application", "Environment", "Owner", "ManagedBy", "GeneratedBy", "A2IJobId"]

# Taggable resources whose tags are known at plan time (tags_all is set).
tagged contains rc if {
	some rc in input.resource_changes
	rc.mode == "managed"
	rc.change.after != null
	is_object(object.get(rc.change.after, "tags_all", null))
}

deny contains v if {
	some rc in tagged
	some tag in required
	object.get(rc.change.after.tags_all, tag, "") == ""
	v := lib.violation("TAG-001", rc, sprintf("the mandatory tag %s is missing", [tag]))
}
