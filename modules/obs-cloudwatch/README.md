# obs-cloudwatch

Approved module (DESIGN.md §10). It builds a workload's own CloudWatch log groups and its
CloudWatch alarms.

**Handles IR types:** `cloudwatch_log_group`, `cloudwatch_alarm`.
**Used by:** the Observability tool (DESIGN.md §9). Alarm targets come from `compute-asg`,
`compute-ec2`, `data-rds` and `network-alb`. The log key comes from `security-kms`, and
`security-iam-role` takes `log_group_arns` so the servers can write to these log groups.

Diagrams rarely draw logs or alarms. The Requirements agent usually infers them (origin
`inferred`, with a rationale), and the engineer can change them in review.

Flow logs are built by `network-vpc`, and database logs by `data-rds`, next to the resources they
log. This module covers everything else.

## How a diagram becomes logs and alarms

| IR item | Input |
|---|---|
| `cloudwatch_log_group` `retention_days` | `log_groups.<id>.retention_days` (default 365) |
| `cloudwatch_log_group` `source` | Nothing here; the source's role gets write access through `log_group_arns` |
| `cloudwatch_alarm` `target` | `alarms.<id>.target`: the target's type and its name, ID or ARN from its module |
| `cloudwatch_alarm` `metric`, `threshold` | `alarms.<id>.metric`, `alarms.<id>.threshold` |

The names follow config/naming.yaml: `log_app` → `/shop/dev/app`, and `alarm_app_cpu` →
`shop-dev-app-cpu-alarm`.

## What it builds

| Resource | Notes |
|---|---|
| CloudWatch log groups | Standard class, encrypted with the workload key, with a retention, and deletion protection on by default |
| CloudWatch metric alarms | One per alarm, with actions enabled and the SNS topics notified |

## Metrics the module knows

An alarm names only its target and a metric. The module fills in the CloudWatch namespace, the
dimensions (for example the load balancer's `app/<name>/<id>` from its ARN), the statistic, the
direction (whether a high or a low value is bad) and what missing data means. Any of these can be
overridden with `statistic`, `comparison` and `treat_missing_data`.

| Target type | Target id | Metrics (statistic, bad when) |
|---|---|---|
| `autoscaling_group` | ASG name (`-asg`) | `CPUUtilization` (Average, high), `CPUCreditBalance` (Minimum, low), `StatusCheckFailed`, `StatusCheckFailed_Instance`, `StatusCheckFailed_System`, `StatusCheckFailed_AttachedEBS` (Maximum, high), `NetworkIn`, `NetworkOut` (Average, high) |
| `ec2_instance` | instance ID (`i-...`) | the same as `autoscaling_group` |
| `rds_instance` | DB identifier (`-rds`) | `CPUUtilization`, `ReadLatency`, `WriteLatency`, `DiskQueueDepth` (Average, high); `FreeStorageSpace`, `FreeableMemory`, `BurstBalance` (Minimum, low); `DatabaseConnections`, `SwapUsage`, `ReplicaLag` (Maximum, high) |
| `alb` | load balancer ARN | `HTTPCode_ELB_5XX_Count`, `HTTPCode_Target_5XX_Count`, `RejectedConnectionCount`, `TargetConnectionErrorCount`, `ClientTLSNegotiationErrorCount`, `RequestCount` (Sum, high); `TargetResponseTime` (Average, high) |
| `target_group` | target group ARN, plus `load_balancer_arn` | `HealthyHostCount` (Minimum, low); `UnHealthyHostCount` (Maximum, high); `HTTPCode_Target_5XX_Count`, `RequestCountPerTarget` (Sum, high); `TargetResponseTime` (Average, high) |

Missing data:

- **Error counts** are only reported when errors happen, so no data counts as "fine"
  (`notBreaching`).
- **`HealthyHostCount`** with no data means the load balancer sees no servers at all, so no data
  counts as "alarm" (`breaching`).
- **Everything else** uses CloudWatch's default (`missing`).

By default an alarm fires when 3 periods of 5 minutes in a row are bad. `period`,
`evaluation_periods` and `datapoints_to_alarm` change that; for example, 2 of 3 gives "M out of N"
alarms that ignore one-off spikes.

## Notifications

`alarm_topic_arns` lists the SNS topics told when an alarm fires and, with `notify_on_ok`, when it
clears. With no topics the alarms only show in the console, which is fine for a demo but not for
production. The engine's `review-and-approval` topic is for the engine itself; a workload should
have its own alert topic.

## Secure defaults

These can't be turned off through inputs:

- **Encrypted logs.** Every log group uses the workload's customer-managed key.
- **Logs are kept for a fixed time** (default 365 days, never forever).
- **The key covers only these log groups.** The `security-kms` key lets CloudWatch Logs use it only
  for `/{Application}/{Environment}/*`, so the module refuses any other log group name.
- **Deletion protection** is on by default, and can't be turned off in prod. Turn it off before
  removing a log group in another environment, or Terraform's delete will fail.
- **Actions are always enabled** on alarms, and notifications go only to SNS.
- **Tags** on every log group and alarm.

## Inputs

| Input | Required | Description |
|---|---|---|
| `log_groups` | no | Map of IR id → `{name, ir_resource_id, retention_days = 365, deletion_protection = true}` |
| `kms_key_arn` | when there are log groups | `security-kms` output `key_arns`, for a key with `cloudwatch_logs` access |
| `alarms` | no | Map of IR id → `{name, ir_resource_id, description, target = {type, id, load_balancer_arn}, metric, threshold, statistic, comparison, period = 300, evaluation_periods = 3, datapoints_to_alarm, treat_missing_data}` |
| `alarm_topic_arns` | no | Up to 5 SNS topic ARNs |
| `notify_on_ok` | no | Also notify when an alarm clears (default true) |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

The module refuses, before anything is created:

- names outside the convention;
- a retention CloudWatch doesn't offer;
- a log group outside `/{Application}/{Environment}/`;
- log groups without a key, or a key alias in place of a key ARN;
- unprotected log groups in prod;
- an unknown target type, or a target id of the wrong kind;
- a target group alarm without its load balancer;
- a metric the target doesn't have;
- a negative threshold;
- an unknown statistic, comparison or missing-data setting;
- a period that isn't whole minutes, or an evaluation longer than a day;
- more datapoints than periods;
- an alarm without a description;
- topics that aren't SNS;
- missing or reserved tags.

## Outputs

`log_group_names`, `log_group_arns` (for `security-iam-role`), `alarm_arns`, `alarm_names`.

## Example

[`examples/three-tier`](examples/three-tier) builds the logs and alarms for the three-tier sample:

- a 90-day log group for the app servers;
- alarms on app CPU, no healthy servers behind the load balancer, load balancer 5xx errors and
  low database storage.

```hcl
module "observability" {
  source = "<registry>/modules/obs-cloudwatch/1.0.0.zip"

  log_groups  = { log_app = { name = "/shop/dev/app", ir_resource_id = "log_app", retention_days = 90 } }
  kms_key_arn = module.keys.key_arns["kms_data"]
  alarms = {
    alarm_app_cpu = {
      name           = "shop-dev-app-cpu-alarm"
      ir_resource_id = "alarm_app_cpu"
      description    = "App servers have averaged over 80% CPU for 15 minutes."
      target         = { type = "autoscaling_group", id = module.app.autoscaling_group_name }
      metric         = "CPUUtilization"
      threshold      = 80
    }
  }
  alarm_topic_arns = [aws_sns_topic.alerts.arn]
  tags             = local.tags
}
```

## Cost

In us-east-1:

- **Alarms:** $0.10 per standard alarm a month, so $0.40 for the example's four.
- **Logs:** $0.50 per GB ingested and $0.03 per GB-month stored. Logs are usually the larger
  cost, which is why every log group has a retention.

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
