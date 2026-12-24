# Policy library

The security rules every generated deployment must meet, written in Rego for [OPA](https://www.openpolicyagent.org/). The same files have two readers:
- **The Standards agent** reads them through `list_policies` and `read_policy` (`src/tools/policies.py`) and reports, for each resource, pass / auto_remediated / risk / not_applicable.
- **The validator** runs them against the real `terraform plan` (step 6).

| ID | Rule | Severity |
|---|---|---|
| S3-001 | Buckets block all public access | critical |
| S3-002 | Buckets are encrypted with a KMS key (a log bucket may use SSE-S3) | high |
| S3-003 | Buckets refuse requests without TLS | medium |
| RDS-001 | Databases are never publicly accessible | critical |
| RDS-002 | Database storage is encrypted with a KMS key | high |
| RDS-003 | Backups kept at least 7 days; deletion protection (required in prod) | medium |
| RDS-004 | Prod databases are Multi-AZ | high |
| EC2-001 | Servers require IMDSv2 | high |
| EC2-002 | Servers get no public IP addresses | high |
| EC2-003 | Server disks are encrypted | high |
| NET-001 | Internet ingress only on TCP 80 and 443 | critical |
| NET-002 | Every VPC has flow logs (all traffic) | medium |
| ALB-001 | Load balancers serve HTTPS only (TLS 1.2+); HTTP only redirects | high |
| LOG-001 | Log groups are KMS-encrypted and kept 90 days or more, never forever | medium |
| TAG-001 | Resources carry the mandatory tags | low |

## Layout

- `<id>.rego`: one policy per file, in package `a2i.policies.<id>` (e.g. `a2i.policies.rds_001`). Its `# METADATA` header holds:
  - the title and description;
  - `custom` fields: `id`, `severity`, `ir_types` (or `applies_to_all`), `terraform_types`, `satisfied_by` (`module` or `design`) and `remediation`.
- **`deny` and `warn`:**
  - `deny` lists known violations.
  - `warn` lists what can't be checked at plan time. Some values (KMS key ARNs, policy text) are only known at apply. These count as set, because Terraform only marks a value unknown when the configuration sets it.
- `lib/plan.rego`: shared helpers.
- `main.rego`: collects every policy's results into `data.a2i.main` = `{passed, violations, warnings}`.

## Running

```bash
terraform -chdir=<folder> plan -out=tfplan && terraform -chdir=<folder> show -json tfplan > plan.json
opa eval -f pretty -d policies -i plan.json data.a2i.main
opa check --strict policies/ && opa fmt --list policies/   # compile and format checks
uv run pytest tests/test_policies.py                        # every policy, against a real plan
```

`tests/fixtures/plan_three_tier.json` is a real plan of the generated three-tier example, and every policy passes on it. Each test breaks one setting and checks that the right policy reports the right resource.

## Adding a policy

1. Create `<id>.rego` with the header and package naming above, and add `deny` (and `warn` if needed) rules.
2. Add a break for it in `tests/test_policies.py`. `test_every_policy_is_exercised_by_a_break` fails until you do.
3. Run `opa fmt -w policies/` and the tests.
