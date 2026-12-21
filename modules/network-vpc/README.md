# network-vpc

Approved module (DESIGN.md §10). It builds the network of a workload: one VPC with tiered
subnets, an internet gateway, NAT gateways, route tables, a locked-down default security group and
VPC flow logs.

**Handles IR types:** `vpc`, `subnet`, `internet_gateway`, `nat_gateway`.
**Used by:** the Network tool (DESIGN.md §9), together with `network-alb` for load balancers.

## What it builds

| Resource | How many | Notes |
|---|---|---|
| VPC | 1 | DNS support and hostnames on |
| Subnets | one per entry in `subnets` | Tier `public`, `private_app` or `private_data`; never auto-assign public IPs |
| Internet gateway | 0 or 1 | Required when any subnet is public |
| NAT gateways + Elastic IPs | one per entry in `nat_gateways` | Each sits in a public subnet |
| Route tables | one per entry in `route_tables` | See routing below |
| Default security group | 1 (adopted) | All rules removed |
| Flow logs | 1 | All traffic, to a KMS-encrypted log group, through a dedicated role |

### Routing

- A route table used by **public** subnets gets `0.0.0.0/0 → internet gateway`.
- A **private** route table with `nat_gateway` set gets `0.0.0.0/0 → that NAT gateway`. Use one
  table per AZ, each pointing at the NAT gateway in the same AZ, so an AZ outage doesn't cut off
  the others.
- A private route table without `nat_gateway` has **no internet route**. Use this for the data
  tier.

## Secure defaults

These can't be turned off through inputs:

- Flow logs always on, for all traffic by default, kept at least 90 days (365 by default) and
  encrypted with the customer-managed key you pass in.
- The flow-log role trusts only VPC Flow Logs in this account and writes only to its own log group.
- The default security group has no rules, so nothing can use it by accident.
- Subnets never assign public IPs. Internet traffic comes in through a load balancer, and outbound
  traffic leaves through NAT.
- Names must follow `config/naming.yaml`, and every resource carries the mandatory tags.

## Inputs

All names come from the Assembly tool (`src/tools/naming.py`); the module only checks them. Keys
of `subnets` and `nat_gateways` are IR resource ids.

| Input | Required | Description |
|---|---|---|
| `vpc` | yes | `{name, cidr, ir_resource_id}`. Name ends in `-vpc`, CIDR /16 to /28 |
| `subnets` | yes | Map of `{name, cidr, availability_zone, tier, route_table, ir_resource_id}`. Name ends in `-snet`; `route_table` is a key of `route_tables` |
| `internet_gateway` | no | `{name, ir_resource_id}` (name ends in `-igw`), or null |
| `nat_gateways` | no | Map of `{name, subnet, ir_resource_id}`. Name ends in `-nat`; `subnet` is the key of a public subnet |
| `route_tables` | yes | Map of `{name, nat_gateway?}`. Name ends in `-rt` |
| `flow_logs` | yes | `{log_group_name, role_name, kms_key_arn, retention_days = 365, traffic_type = "ALL"}` |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets per resource |

The module refuses, before anything is created:

- names outside the convention;
- a VPC larger than /16;
- a subnet CIDR that isn't a network address;
- an unknown tier;
- a public subnet without an internet gateway;
- a NAT gateway outside a public subnet;
- a route table shared by public and private subnets, or a public one routed through NAT;
- missing or reserved tags;
- log retention under 90 days;
- a KMS alias instead of a key ARN.

## Outputs

`vpc_id`, `vpc_cidr_block`, `subnet_ids` (by IR id), `subnet_ids_by_tier`,
`internet_gateway_id`, `nat_gateway_ids`, `nat_public_ips`, `route_table_ids`,
`default_security_group_id`, `flow_log_id`, `flow_log_group_arn`.

## Example

[`examples/three-tier`](examples/three-tier) builds the network of
`src/ir/examples/three_tier_web.json` over two AZs: two public, two app and two data subnets, a
NAT gateway per AZ, and a data tier without internet access.

```hcl
module "network" {
  source = "<registry>/modules/network-vpc/1.0.0.zip"

  vpc              = { name = "shop-dev-main-vpc", cidr = "10.0.0.0/16", ir_resource_id = "vpc_main" }
  internet_gateway = { name = "shop-dev-igw", ir_resource_id = "igw" }
  subnets = {
    subnet_public_a = { name = "shop-dev-public-a-snet", cidr = "10.0.0.0/24", availability_zone = "us-east-1a", tier = "public", route_table = "public", ir_resource_id = "subnet_public_a" }
    subnet_app_a    = { name = "shop-dev-app-a-snet", cidr = "10.0.10.0/24", availability_zone = "us-east-1a", tier = "private_app", route_table = "app_a", ir_resource_id = "subnet_app_a" }
  }
  nat_gateways = { nat_a = { name = "shop-dev-a-nat", subnet = "subnet_public_a", ir_resource_id = "nat_a" } }
  route_tables = {
    public = { name = "shop-dev-public-rt" }
    app_a  = { name = "shop-dev-app-a-rt", nat_gateway = "nat_a" }
  }
  flow_logs = { log_group_name = "/shop/dev/main-vpc-flow", role_name = "shop-dev-main-vpc-flow-role", kms_key_arn = module.logs_key.arn }
  tags      = { Application = "shop", Environment = "dev", Owner = "platform-team", CostCenter = "1234", ManagedBy = "terraform", GeneratedBy = "arch-to-infra-engine", A2IJobId = "…" }
}
```

## Cost

NAT gateways are the main cost: about $0.045 an hour each (about $33 a month) plus $0.045 per GB
processed, and the public IPv4 address of each costs about $3.60 a month. One NAT gateway per AZ
is the resilient default; a dev environment may use one shared NAT gateway. Flow logs cost
CloudWatch Logs ingestion ($0.50 per GB) and storage.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
