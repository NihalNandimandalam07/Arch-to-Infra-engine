# compute-asg

Approved module (DESIGN.md §10). It builds an Auto Scaling group of private servers from a
hardened launch template, registers them with load balancer target groups, scales them on CPU and
replaces them gradually when the template changes.

**Handles IR types:** `autoscaling_group`.
**Used by:** the Compute tool (DESIGN.md §9). It takes the app subnets from `network-vpc`, the
security group from `security-sg`, the instance profile from `security-iam-role`, the key from
`security-kms` and target groups from `network-alb`.

## How a diagram becomes servers

`asg_app` in `src/ir/examples/three_tier_web.json` is drawn as "EC2 Auto Scaling t3.medium" with
`min_size: 2`, `max_size: 4` and `os: amazon-linux-2023`. The link `alb_web → asg_app :
http/8080` makes it a target of the load balancer.

| IR property | Input |
|---|---|
| `instance_type`, `os` | `instance.instance_type`, `instance.os` (`unknown` must be resolved in review) |
| `min_size`, `max_size`, `desired_capacity` | the same names in `autoscaling_group` |

The group and its launch template share the component: `shop-dev-app-asg` and `shop-dev-app-lt`.

## What it builds

| Resource | Notes |
|---|---|
| Launch template | Image, instance type, instance profile, IMDSv2, private network interface, encrypted root volume, detailed monitoring, tags for servers, volumes and network interfaces |
| Auto Scaling group | In the given subnets; registered with the target groups; rolling instance refresh |
| Scaling policy | Target tracking on average CPU (60% by default), unless `cpu_scaling = false` |

### Images

Unless `instance.ami_id` pins one, the module reads the latest AWS-published image ID for the OS
from public SSM parameters:

| `os` | Image | Architecture |
|---|---|---|
| `amazon-linux-2023` | Amazon Linux 2023 | x86_64 or arm64 |
| `ubuntu` | Ubuntu 24.04 LTS (Canonical) | amd64 or arm64 |
| `windows` | Windows Server 2022 Base | x86_64 only |

Graviton instance types (`t4g`, `m7g`, `c7gn`, …) get the arm64 image. When AWS publishes a new
image, the next plan shows a new launch template version, and the instance refresh replaces the
servers a few at a time. A pinned `ami_id` stays fixed until it is changed, and its architecture
must match the instance type.

## Secure defaults

These can't be turned off through inputs:

- **IMDSv2 only, one hop.** Credentials from the instance metadata service need a session token
  (this blocks the usual SSRF route to them), and containers on the server can't reach it.
- **No public IPs.** Servers live in private subnets. Traffic comes in through the load balancer
  and goes out through NAT.
- **Encrypted root volumes** (gp3) with the workload key. That key needs
  `service_access = ["autoscaling"]` in `security-kms`, so Auto Scaling can attach them.
- **Least-privilege identity.** Servers run with the given instance profile. Session Manager
  access comes from `security-iam-role`, so no SSH key or open port 22 is needed.
- **Health and rollout.** With target groups, health comes from the load balancer, so a server
  that stops answering is replaced. Template changes roll out keeping at least 90% of capacity in
  service.
- **Tags** go on the group, the servers, their volumes and network interfaces.

## Inputs

| Input | Required | Description |
|---|---|---|
| `autoscaling_group` | yes | `{name, launch_template_name, ir_resource_id, min_size, max_size, desired_capacity, cpu_scaling = true, cpu_target_percent = 60, health_check_grace_period = 300}` |
| `instance` | yes | `{instance_type, os, ami_id, root_volume_size_gb (20, or 50 for Windows), user_data}` |
| `subnet_ids` | yes | App subnets (`network-vpc` `subnet_ids_by_tier["private_app"]`) |
| `security_group_ids` | yes | 1 to 5 security groups (`security-sg`) |
| `instance_profile_name` | yes | `security-iam-role` output `instance_profile_name` |
| `kms_key_arn` | yes | Key for the volumes (`security-kms`) |
| `target_group_arns` | no | `network-alb` output `target_group_arns` values |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

The module refuses, before anything is created:

- sizes out of order (`min_size <= desired_capacity <= max_size`);
- names outside the convention;
- an `unknown` OS;
- Windows on a Graviton instance type;
- a pinned image built for another architecture;
- a root volume under 8 GB, or user data over 16 KB;
- a key alias in place of a key ARN;
- missing or reserved tags.

## Outputs

`autoscaling_group_name` (for alarms), `autoscaling_group_arn`, `launch_template_id`,
`launch_template_latest_version`, `ami_id`.

## Example

[`examples/app-servers`](examples/app-servers) builds `asg_app` as described above.

```hcl
module "app_servers" {
  source = "<registry>/modules/compute-asg/1.0.0.zip"

  autoscaling_group     = { name = "shop-dev-app-asg", launch_template_name = "shop-dev-app-lt", ir_resource_id = "asg_app", min_size = 2, max_size = 4, desired_capacity = 2 }
  instance              = { instance_type = "t3.medium", os = "amazon-linux-2023" }
  subnet_ids            = module.network.subnet_ids_by_tier["private_app"]
  security_group_ids    = [module.security_groups.security_group_ids["sg_app"]]
  instance_profile_name = module.app_role.instance_profile_name
  kms_key_arn           = module.keys.key_arns["kms_data"]
  target_group_arns     = [module.alb.target_group_arns["asg_app"]]
  tags                  = local.tags
}
```

## Cost

The example runs 2 to 4 `t3.medium` servers at about $0.042 an hour each (about $30 a month) in
us-east-1, plus 20 GB of gp3 per server (about $1.60 a month) and detailed monitoring (about $2.10
a month per server). A Graviton `t4g.medium` costs about 20% less.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

No checkov checks are skipped.

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
