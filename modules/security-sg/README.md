# security-sg

Approved module (DESIGN.md §10). It builds the security groups of a workload and their rules.
Each rule allows one port between a group and one peer. Everything else is blocked.

**Handles IR types:** `security_group`.
**Used by:** the Security & IAM tool (DESIGN.md §9). The group IDs it outputs go to
`network-alb`, `compute-asg` and `data-rds`.

## How a diagram becomes security groups

Diagrams rarely draw security groups, but their links say exactly what must be allowed
(DESIGN.md §7.2). The Requirements agent adds one group per workload (`origin: inferred`), and
each link becomes a pair of rules: egress on the sender's group and ingress on the receiver's.
For `src/ir/examples/three_tier_web.json`:

| Link | Rules |
|---|---|
| `users → alb_web : https/443` | `sg_alb` ingress TCP 443 from `0.0.0.0/0` (plus TCP 80 for the HTTPS redirect) |
| `alb_web → asg_app : http/8080` | `sg_alb` egress TCP 8080 to `sg_app`; `sg_app` ingress TCP 8080 from `sg_alb` |
| `asg_app → rds_main : postgres/5432` | `sg_app` egress TCP 5432 to `sg_db`; `sg_db` ingress TCP 5432 from `sg_app` |
| `asg_app → s3_assets : https` | `sg_app` egress TCP 443 to `0.0.0.0/0` (through NAT), or to the S3 prefix list when the VPC has an S3 gateway endpoint |

Rules between groups name the other **group**, not an address range, so they keep working when
instances are replaced or scaled.

All the groups of a workload go into **one** module call, so rules can refer to each other by
key (`from_group = "sg_alb"`). The groups are created first and the rules after them, so two
groups can refer to each other without a dependency cycle.

## What it builds

| Resource | How many | Notes |
|---|---|---|
| Security groups | one per entry in `security_groups` | In `vpc_id`; start with no rules |
| Ingress rules | one per entry in each group's `ingress` | `aws_vpc_security_group_ingress_rule` |
| Egress rules | one per entry in each group's `egress` | `aws_vpc_security_group_egress_rule` |

Each rule is its own resource, keyed by what it allows (`sg_db/tcp/5432/sg_app`) rather than its
position in a list. Removing one rule therefore never recreates the others.

## Secure defaults

These can't be turned off through inputs:

- **Deny by default.** A new group allows nothing. Terraform removes the allow-all egress rule
  AWS adds to new groups, so outbound traffic must be listed too.
- **One port per rule, TCP or UDP only.** There are no "all traffic", "all ports" or port-range
  rules.
- **Internet ingress only for the load balancer.** Ingress from `0.0.0.0/0` is refused unless the
  group is marked `internet_facing`, and even then only on TCP 80 and 443 (DESIGN.md D11).
  Port 80 is there only for the load balancer's redirect to HTTPS.
- **Traceable rules.** Every rule has a description, generated when none is given (`TCP 5432
  from shop-dev-app-sg`). Rules derived from a diagram link carry the link id in the `A2ILinkId`
  tag.
- **Names** must follow `config/naming.yaml`, and every resource carries the mandatory tags.

## Inputs

| Input | Required | Description |
|---|---|---|
| `vpc_id` | yes | VPC of the groups (`network-vpc` output `vpc_id`) |
| `security_groups` | yes | Map keyed by IR id of `{name, description, ir_resource_id, internet_facing = false, ingress = [], egress = []}`. Name ends in `-sg` |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name`, `A2IResourceId` and `A2ILinkId`, which the module sets |

An ingress rule is `{port, protocol = "tcp", description, derived_from_link}` plus **exactly one**
of `from_group` (a key of `security_groups`), `from_cidr` or `from_prefix_list`. An egress rule
has the same fields with `to_group`, `to_cidr` or `to_prefix_list`.

The module refuses, before anything is created:

- ingress from `0.0.0.0/0` on any port other than TCP 80/443, or on a group not marked
  `internet_facing`;
- a rule with no peer or with two peers;
- a `from_group` or `to_group` that isn't in the map;
- any protocol other than TCP or UDP;
- a CIDR with host bits set (`10.0.1.5/16`);
- the same rule twice in a group;
- names outside the convention, or starting with `sg-` (AWS reserves it);
- descriptions with characters AWS doesn't accept;
- missing or reserved tags.

## Outputs

`security_group_ids` and `security_group_arns` (by IR id), `ingress_rule_ids`,
`egress_rule_ids` (by rule key).

## Example

[`examples/three-tier`](examples/three-tier) builds the three groups in the table above.

```hcl
module "security_groups" {
  source = "<registry>/modules/security-sg/1.0.0.zip"

  vpc_id = module.network.vpc_id
  security_groups = {
    sg_app = {
      name           = "shop-dev-app-sg"
      description    = "App servers: traffic from the load balancer only"
      ir_resource_id = "sg_app"
      ingress        = [{ port = 8080, from_group = "sg_alb", derived_from_link = "l_alb_app" }]
      egress         = [{ port = 5432, to_group = "sg_db", derived_from_link = "l_app_db" }]
    }
    # sg_alb, sg_db …
  }
  tags = { Application = "shop", Environment = "dev", Owner = "platform-team", CostCenter = "1234", ManagedBy = "terraform", GeneratedBy = "arch-to-infra-engine", A2IJobId = "…" }
}
```

## Cost

Security groups and rules are free. The default quotas are 60 inbound and 60 outbound rules per
group, and 5 groups per network interface.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

Two checkov checks are skipped in `main.tf`, each with its reason:

- `CKV2_AWS_5`: groups are attached by the modules of the resources that use them.
- `CKV_AWS_260`: `0.0.0.0/0` on port 80 is allowed only for an `internet_facing` group, for the
  HTTPS redirect, and `variables.tf` enforces that.

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
