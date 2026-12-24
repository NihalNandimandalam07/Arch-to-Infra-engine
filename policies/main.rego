# Every policy's results in one place: `opa eval -d policies -i plan.json data.a2i.main`.
# Each policy lives in package a2i.policies.<id> and has `deny` (known violations) and may have
# `warn` (what it can't check at plan time). A plan passes when `violations` is empty.
package a2i.main

violations := sort_by_key([v |
	some name
	some v in data.a2i.policies[name].deny
])

warnings := sort_by_key([v |
	some name
	some v in data.a2i.policies[name].warn
])

passed := count(violations) == 0

sort_by_key(items) := [item |
	some key in sort({sprintf("%s|%s|%s", [i.policy, i.resource, i.message]) | some i in items})
	some item in items
	sprintf("%s|%s|%s", [item.policy, item.resource, item.message]) == key
]
