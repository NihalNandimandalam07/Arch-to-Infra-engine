# data-rds

Approved module (DESIGN.md §10). It builds one private, encrypted RDS database (PostgreSQL, MySQL
or MariaDB) with its subnet group, a parameter group that requires TLS, and encrypted log groups.

**Handles IR types:** `rds_instance`.
**Used by:** the Database tool (DESIGN.md §9). It takes the data subnets from `network-vpc`, the
security group from `security-sg`, keys from `security-kms` and the monitoring role from
`security-iam-role`.

## How a diagram becomes a database

`rds_main` in `src/ir/examples/three_tier_web.json` is drawn as "Amazon RDS PostgreSQL" with
`multi_az: true`. The diagram gives no version or size, so the Requirements agent fills them in
(`origin: inferred`): PostgreSQL 16 on `db.t4g.medium`, with 20 GB that may grow to 100 GB.

| IR property | Input |
|---|---|
| `engine` | `engine` (`unknown` must be resolved in review) |
| `engine_version`, `instance_class`, `allocated_storage_gb`, `multi_az` | the same names |
| `read_replicas` | not built by this version |

## What it builds

| Resource | Notes |
|---|---|
| DB instance | gp3 storage, optional storage autoscaling |
| DB subnet group | The data subnets, in at least two AZs |
| DB parameter group | TLS required; slow queries (over 1 s) logged; for PostgreSQL, schema changes (`ddl`) logged |
| CloudWatch log groups | One per exported log, encrypted and with retention |
| Master password secret | Created and rotated by RDS in Secrets Manager |

## Secure defaults

These can't be turned off through inputs:

- **Private only.** `publicly_accessible = false`, in the data subnets, behind the database
  security group (which accepts the engine port from the app group only).
- **Encrypted with the workload key:** storage, snapshots, Performance Insights and the password
  secret.
- **No password in code or state.** RDS generates the master password, keeps it in Secrets
  Manager and rotates it. Applications should prefer IAM database authentication, which is on.
- **TLS required:** `rds.force_ssl = 1` (PostgreSQL) or `require_secure_transport = 1`
  (MySQL, MariaDB), with the `rds-ca-rsa2048-g1` certificate authority.
- **Backups can't be switched off.** They are kept 1 to 35 days (7 by default), a final snapshot
  is taken on deletion, and automated backups are kept after the instance is deleted.
- **Deletion protection** is on by default. In **prod**, Multi-AZ and deletion protection are both
  required (DESIGN.md D11), and the module refuses anything else.
- **Monitoring always on:** Enhanced Monitoring (every 60 s by default), Performance Insights (7
  days, free tier) and log exports (PostgreSQL: `postgresql`, `upgrade`; MySQL and MariaDB:
  `error`, `general`, `slowquery`).
- **Encrypted log groups.** RDS would create its log groups unencrypted and keep them forever, so
  the module creates them first with the logs key and a retention of at least 90 days.
- **Updates:** minor versions are installed automatically in the maintenance window; major
  upgrades happen only when asked.

### The logs key

RDS fixes its log group names: `/aws/rds/instance/<database>/<log>`. The logs key's policy must let
CloudWatch Logs use the key for them. `security-kms` 1.1.0 and later does this for
`/aws/rds/instance/{prefix}-{env}-*` when the key has `service_access = ["cloudwatch_logs"]`.

## Inputs

| Input | Required | Description |
|---|---|---|
| `database` | yes | `{name, ir_resource_id, engine, engine_version, instance_class, allocated_storage_gb = 20, max_allocated_storage_gb, multi_az = false, database_name, master_username = "dbadmin", port, backup_retention_days = 7, backup_window, maintenance_window, deletion_protection = true, monitoring_interval = 60}` |
| `subnet_ids` | yes | Data subnets in at least two AZs (`network-vpc` `subnet_ids_by_tier["private_data"]`) |
| `security_group_ids` | yes | 1 to 5 security groups (`security-sg`) |
| `kms_key_arn` | yes | Key for storage, snapshots, Performance Insights and the secret (`security-kms`) |
| `monitoring_role_arn` | yes | Enhanced Monitoring role (`security-iam-role` with `assumed_by = "rds_monitoring"`) |
| `logs` | yes | `{kms_key_arn, retention_days = 365}` |
| `tags` | yes | The mandatory tags (DESIGN.md §16.2) except `Name` and `A2IResourceId`, which the module sets |

Supported versions: PostgreSQL 13 to 17, MySQL 8.0 and 8.4, MariaDB 10.6, 10.11 and 11.4. A
major version (`16`) or a full version (`16.4`) is accepted.

The module refuses, before anything is created:

- names outside the convention;
- an `unknown` engine, or an unsupported version;
- a reserved or well-known master username (`admin`, `root`, `postgres`, …);
- backups switched off;
- monitoring switched off;
- a storage maximum not larger than the starting size;
- fewer than two subnets;
- log retention under 90 days;
- a key alias in place of a key ARN;
- single-AZ or unprotected databases in prod;
- missing or reserved tags.

## Outputs

`db_instance_identifier`, `db_instance_arn`, `db_instance_resource_id` (for `rds-db:connect`),
`endpoint_address`, `port`, `master_user_secret_arn`, `log_group_names`.

## Example

[`examples/postgres`](examples/postgres) builds `rds_main` as described above.

```hcl
module "database" {
  source = "<registry>/modules/data-rds/1.0.0.zip"

  database = {
    name                     = "shop-dev-main-rds"
    ir_resource_id           = "rds_main"
    engine                   = "postgres"
    engine_version           = "16"
    instance_class           = "db.t4g.medium"
    max_allocated_storage_gb = 100
    multi_az                 = true
    database_name            = "shop"
  }
  subnet_ids          = module.network.subnet_ids_by_tier["private_data"]
  security_group_ids  = [module.security_groups.security_group_ids["sg_db"]]
  kms_key_arn         = module.keys.key_arns["kms_data"]
  monitoring_role_arn = module.rds_monitoring_role.role_arn
  logs                = { kms_key_arn = module.keys.key_arns["kms_logs"] }
  tags                = local.tags
}
```

## Cost

The example (PostgreSQL, `db.t4g.medium`, Multi-AZ, 20 GB gp3) costs roughly $0.13 an hour, about
$95 a month, for the instance in us-east-1, plus storage (about $0.23 per GB-month for Multi-AZ
gp3). Single-AZ halves the instance and storage cost. Backups up to the database's size are free;
Performance Insights with 7 days' retention is free; Enhanced Monitoring is billed as CloudWatch
Logs. The password secret costs $0.40 a month.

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
