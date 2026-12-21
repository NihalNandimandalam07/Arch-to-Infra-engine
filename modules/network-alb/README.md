# network-alb

Approved module (DESIGN.md §10). It builds an Application Load Balancer that serves HTTPS only:
the load balancer, an HTTPS listener, an optional HTTP listener that only redirects to HTTPS,
target groups with health checks, path rules, access logs and an optional AWS WAF web ACL.

**Handles IR types:** `alb`.
**Used by:** the Network tool (DESIGN.md §9), together with `network-vpc`.

## What it builds

| Resource | How many | Notes |
|---|---|---|
| Application Load Balancer | 1 | `internet-facing` in public subnets or `internal` in private subnets; at least two AZs |
| HTTPS listener | 1 | ACM certificate, TLS 1.3 policy; forwards to `default_target_group` |
| Extra certificates | one per entry in `additional_certificate_arns` | More host names on the same listener (SNI) |
| HTTP listener | 0 or 1 | Port 80, **redirect to HTTPS only** (301); on by default |
| Target groups | one per entry in `target_groups` | Health check on the traffic port; default codes 200–399 |
| Listener rules | one per target group with `path_patterns` | e.g. `/api/*` to the API group; everything else to the default group |
| WAF association | 0 or 1 | When `web_acl_arn` is set |

The module doesn't create the security group, certificate or log bucket. They come from
`security-sg`, ACM and `storage-s3`, and the Assembly tool wires their outputs in.

### How a diagram maps to it

In `src/ir/examples/three_tier_web.json`:

- `alb_web` has `scheme: internet-facing` and a `443/HTTPS` listener, so the load balancer goes in
  the public subnets with an HTTPS listener.
- The link `alb_web → asg_app : http/8080` becomes the target group `asg_app` (`shop-dev-app-tg`) on
  port 8080, which is the default target group.
- An `HTTP` listener drawn on a diagram doesn't become a forwarding HTTP listener. It becomes HTTPS
  plus the port 80 redirect, so a certificate is always needed. If the diagram doesn't name one,
  that becomes a review question.

## Secure defaults

These can't be turned off through inputs:

- **HTTPS only.** Port 80 can only redirect to HTTPS; it never forwards traffic. Only TLS 1.3
  security policies are accepted (TLS 1.2 is the lowest version a client may use), and the
  default is `ELBSecurityPolicy-TLS13-1-2-2021-06`.
- **Request hardening.** Invalid HTTP headers are dropped, desync mitigation is `defensive`
  (refuses requests that could smuggle a second request), the client address is appended to
  `X-Forwarded-For`, and an attached WAF fails closed.
- **Access logs** are always on.
- **Names** must follow `config/naming.yaml` (ALB and target group names at most 32 characters),
  and every resource carries the mandatory tags.

**Deletion protection** is on by default. It can be switched off (`deletion_protection = false`),
for example in dev, so a test stack can be destroyed.

## Inputs

All names come from the Assembly tool (`src/tools/naming.py`); the module only checks them. Keys
of `target_groups` are the IR ids of the workloads they serve.

| Input | Required | Description |
|---|---|---|
| `load_balancer` | yes | `{name, scheme, subnet_ids, security_group_ids, ir_resource_id, idle_timeout = 60, deletion_protection = true}`. Name ends in `-alb`, at most 32 characters, not starting with `internal-`; at least 2 subnets; 1 to 5 security groups |
| `vpc_id` | yes | VPC of the target groups (`network-vpc` output `vpc_id`) |
| `https_listener` | yes | `{certificate_arn, port = 443, ssl_policy = "ELBSecurityPolicy-TLS13-1-2-2021-06", additional_certificate_arns = []}` |
| `redirect_http` | no | Port 80 listener that redirects to HTTPS (default `true`) |
| `target_groups` | yes | Map of `{name, port, ir_resource_id, protocol = "HTTP", target_type = "instance", deregistration_delay = 300, path_patterns = [], priority, health_check = {path = "/", matcher = "200-399", interval = 30, timeout = 5, healthy_threshold = 3, unhealthy_threshold = 3}}`. Name ends in `-tg`, at most 32 characters |
| `default_target_group` | yes | Key of `target_groups` that gets every request no path rule matches |
| `access_logs` | yes | `{bucket, prefix}`. See the bucket requirements below |
| `web_acl_arn` | no | Regional WAFv2 web ACL ARN, or null |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets per resource |

The module refuses, before anything is created:

- names outside the convention or over 32 characters;
- a load balancer name starting with `internal-`;
- fewer than two subnets;
- a TLS policy that allows TLS 1.0 or 1.1, or a certificate that isn't from ACM;
- HTTPS on port 80 while the redirect uses port 80;
- a `default_target_group` that doesn't exist or has path rules;
- a path rule without a priority, or two rules with the same priority;
- a health check whose timeout isn't shorter than its interval, or values outside the AWS ranges;
- a log prefix with a leading or trailing `/`;
- missing or reserved tags.

### Access log bucket

AWS writes the logs, so the bucket must be in the same Region, must use **SSE-S3** encryption
(AWS doesn't support KMS keys for load balancer access logs), and its policy must let Elastic
Load Balancing put objects under `<prefix>/AWSLogs/<account id>/`. The principal to allow depends
on the Region; the AWS guide "Enable access logs for your Application Load Balancer" lists it.
The `storage-s3` module will provide a log bucket with this policy.

## Outputs

`alb_arn`, `alb_arn_suffix`, `alb_dns_name`, `alb_zone_id`, `https_listener_arn`,
`http_listener_arn`, `target_group_arns` (by IR id, for `compute-asg`),
`target_group_arn_suffixes` (for CloudWatch alarms in `obs-cloudwatch`).

## Example

[`examples/internet-facing`](examples/internet-facing) builds `alb_web` of
`src/ir/examples/three_tier_web.json`: an internet-facing load balancer, HTTPS on 443, a port 80
redirect, and the app Auto Scaling group behind it on 8080.

```hcl
module "alb" {
  source = "<registry>/modules/network-alb/1.0.0.zip"

  load_balancer = {
    name               = "shop-dev-web-alb"
    scheme             = "internet-facing"
    subnet_ids         = module.network.subnet_ids_by_tier["public"]
    security_group_ids = [module.sg_alb.security_group_id]
    ir_resource_id     = "alb_web"
  }
  vpc_id               = module.network.vpc_id
  https_listener       = { certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/…" }
  target_groups        = { asg_app = { name = "shop-dev-app-tg", port = 8080, ir_resource_id = "asg_app", health_check = { path = "/health" } } }
  default_target_group = "asg_app"
  access_logs          = { bucket = module.logs_bucket.bucket_name, prefix = "alb/web" }
  tags                 = { Application = "shop", Environment = "dev", Owner = "platform-team", CostCenter = "1234", ManagedBy = "terraform", GeneratedBy = "arch-to-infra-engine", A2IJobId = "…" }
}
```

## Cost

An ALB costs about $0.0225 an hour (about $16 a month) plus $0.008 per LCU-hour (load capacity
units, based on new connections, active connections, bytes and rule evaluations). An
internet-facing ALB also has a public IPv4 address per AZ, at about $3.60 a month each. Access
logs cost S3 storage. A WAF web ACL costs $5 a month plus $1 per rule and $0.60 per million
requests.

## Checks

From this directory:

```bash
terraform init -backend=false && terraform test        # offline, mocked AWS provider
tflint --init --config ../.tflint.hcl && tflint --config ../.tflint.hcl
checkov -d . --framework terraform
```

Three checkov checks are skipped in `main.tf`, each with its reason:

- `CKV2_AWS_28` and `CKV2_AWS_76`: WAF is optional, and its rules belong to the web ACL passed in.
- `CKV_AWS_378`: HTTP to targets inside the VPC is allowed, and HTTPS is available per target group.

`tests/test_modules.py` checks that `module.json` matches the variables and outputs, and that the
example inputs follow the contract.
