# compute-ec2

Approved module (DESIGN.md §10). It builds one or more identical private EC2 servers with the same
hardening as `compute-asg`, for servers that aren't part of an Auto Scaling group: a Session
Manager jump host, a fixed set of workers, or a server drawn on its own.

**Handles IR types:** `ec2_instance`.
**Used by:** the Compute tool (DESIGN.md §9). It takes subnets from `network-vpc`, security groups
from `security-sg`, the instance profile from `security-iam-role`, the key from `security-kms`,
and optionally target groups from `network-alb`.

When a diagram draws servers that should scale or replace themselves, the Requirements agent should
prefer `autoscaling_group` (`compute-asg`). Use `compute-ec2` for servers that must stay put.

## How a diagram becomes servers

| IR property | Input |
|---|---|
| `instance_type`, `os` | `instance.instance_type`, `instance.os` (`unknown` must be resolved in review) |
| `count` | `instance.count` (1 to 50) |
| `role` | the component of the name, e.g. `ec2_bastion` → `shop-dev-bastion-ec2` |

Instances have only a `Name` tag (DESIGN.md §16.1). With `count` above 1, each server is numbered
before the type code: `shop-dev-web-1-ec2`, `shop-dev-web-2-ec2`. Servers take the subnets in
turn, so giving one subnet per AZ spreads them across AZs.

## What it builds

| Resource | Notes |
|---|---|
| EC2 instances | `instance.count` of them, from the same image and settings |
| Target group attachments | Every server in every target group given |

## Images and updates

The image is chosen as in `compute-asg`: the latest AWS-published image for the OS from public
SSM parameters (Amazon Linux 2023, Ubuntu 24.04, Windows Server 2022; arm64 for Graviton), or a
pinned `ami_id` whose architecture must match the instance type.

A single server keeps its data on its disk, so **a newer image never replaces a running server**
(the module ignores image changes after creation). Keep servers patched in place with Session
Manager and Patch Manager, or move one to a new image on purpose:

```bash
terraform apply -replace='module.bastion.aws_instance.this[0]'
```

New servers (a higher `count`) start from the current image.

## Secure defaults

These can't be turned off through inputs:

- **IMDSv2 only, one hop.**
- **No public IPs.** Access is through Session Manager (the instance profile from
  `security-iam-role` has `AmazonSSMManagedInstanceCore` by default), so there's no SSH key and
  no open port 22. A "bastion" here is a private jump host for Session Manager port forwarding.
- **Encrypted, tagged root volumes** (gp3) with the workload key.
- **EBS-optimised, with detailed monitoring.**
- **Tags** on the servers and their volumes.

`termination_protection` (off by default) blocks deletion through the API, including by
Terraform, until it's switched off.

## Inputs

| Input | Required | Description |
|---|---|---|
| `instance` | yes | `{name, ir_resource_id, instance_type, os, count = 1, ami_id, root_volume_size_gb (20, or 50 for Windows), user_data, termination_protection = false}` |
| `subnet_ids` | yes | Private subnets, used in turn |
| `security_group_ids` | yes | 1 to 5 security groups (`security-sg`) |
| `instance_profile_name` | yes | `security-iam-role` output `instance_profile_name` |
| `kms_key_arn` | yes | Key for the volumes (`security-kms`) |
| `target_group_arns` | no | `network-alb` output `target_group_arns` values |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

The module refuses, before anything is created:

- names outside the convention;
- a count outside 1 to 50;
- an `unknown` OS;
- Windows on a Graviton instance type;
- a pinned image built for another architecture;
- a root volume under 8 GB, or user data over 16 KB;
- a key alias in place of a key ARN;
- missing or reserved tags.

## Outputs

`instance_ids` (for alarms), `instance_arns`, `private_ips`, `names`, `ami_id`.

## Example

[`examples/bastion`](examples/bastion) builds a `t4g.micro` Amazon Linux 2023 jump host in an app
subnet, reachable only through Session Manager.

```hcl
module "bastion" {
  source = "<registry>/modules/compute-ec2/1.0.0.zip"

  instance              = { name = "shop-dev-bastion-ec2", ir_resource_id = "ec2_bastion", instance_type = "t4g.micro", os = "amazon-linux-2023" }
  subnet_ids            = [module.network.subnet_ids["subnet_app_a"]]
  security_group_ids    = [module.security_groups.security_group_ids["sg_bastion"]]
  instance_profile_name = module.bastion_role.instance_profile_name
  kms_key_arn           = module.keys.key_arns["kms_data"]
  tags                  = local.tags
}
```

## Cost

A `t4g.micro` costs about $0.0084 an hour (about $6 a month) in us-east-1, plus 20 GB of gp3
(about $1.60 a month) and detailed monitoring (about $2.10 a month). Session Manager itself is
free.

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
