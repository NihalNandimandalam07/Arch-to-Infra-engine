"""Contract checks for approved modules (DESIGN.md §10): module.json agrees with the Terraform.

The generation tools validate module inputs against module.json, so it must describe exactly the
variables and outputs the module has. Terraform behaviour itself is tested by each module's
`terraform test` (modules/<name>/tests/).
"""

import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ir import SCHEMA_PATH

MODULES_DIR = Path(__file__).resolve().parents[1] / "modules"
MODULES = sorted(p.parent for p in MODULES_DIR.glob("*/module.json"))
_SCHEMA = json.loads(SCHEMA_PATH.read_text())
IR_TYPES = set(_SCHEMA["$defs"]["resource"]["properties"]["type"]["enum"])
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def blocks(module: Path, kind: str) -> dict[str, str]:
    """Top-level `variable`/`output` blocks of a module: name -> block text."""
    found = {}
    for tf in module.glob("*.tf"):
        text = tf.read_text()
        for m in re.finditer(rf'^{kind} "([a-z0-9_]+)" \{{\n(.*?)^\}}', text, re.M | re.S):
            found[m.group(1)] = m.group(2)
    return found


def contract(module: Path) -> dict:
    return json.loads((module / "module.json").read_text())


def test_there_are_modules():
    assert MODULES, "no modules/*/module.json found"


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_module_metadata(module):
    c = contract(module)
    assert c["name"] == module.name
    assert SEMVER.match(c["version"])
    assert c["ir_types"] and set(c["ir_types"]) <= IR_TYPES
    assert c["secure_defaults"]
    for f in ("main.tf", "variables.tf", "outputs.tf", "versions.tf", "README.md"):
        assert (module / f).is_file(), f"{module.name} is missing {f}"
    assert list((module / "examples").glob("*/main.tf")), f"{module.name} has no example"


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_inputs_match_variables(module):
    schema = contract(module)["inputs"]
    Draft202012Validator.check_schema(schema)
    variables = blocks(module, "variable")
    assert set(schema["properties"]) == set(variables)
    # A variable without a default is required, and the other way round.
    has_default = re.compile(r"^  default\s*=", re.M)
    required = {name for name, body in variables.items() if not has_default.search(body)}
    assert set(schema["required"]) == required


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_outputs_match(module):
    assert set(contract(module)["outputs"]) == set(blocks(module, "output"))


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_example_inputs_follow_the_contract(module):
    validator = Draft202012Validator(contract(module)["inputs"])
    for inputs in module.glob("examples/*/inputs.json"):
        errors = [e.message for e in validator.iter_errors(json.loads(inputs.read_text()))]
        assert errors == [], f"{inputs}: {errors}"


# ---- network-vpc: the contract refuses what the module refuses ---------------------------------

NETWORK = MODULES_DIR / "network-vpc"


@pytest.fixture
def network_inputs() -> dict:
    return json.loads((NETWORK / "examples/three-tier/inputs.json").read_text())


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("vpc", "name"), "Shop_VPC"),
        (("vpc", "cidr"), "10.0.0.0/8"),
        (("subnets", "subnet_app_a", "tier"), "dmz"),
        (("subnets", "subnet_app_a", "name"), "shop-dev-app-a-subnet"),
        (("flow_logs", "retention_days"), 30),
        (("flow_logs", "kms_key_arn"), "alias/shop-dev-logs"),
        (("tags", "Name"), "x"),
        (("tags", "ManagedBy"), "me"),
    ],
)
def test_network_contract_refuses(network_inputs, path, value):
    target = network_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert list(Draft202012Validator(contract(NETWORK)["inputs"]).iter_errors(network_inputs))


def test_network_contract_requires_cost_center(network_inputs):
    del network_inputs["tags"]["CostCenter"]
    assert list(Draft202012Validator(contract(NETWORK)["inputs"]).iter_errors(network_inputs))


def test_network_example_names_follow_the_convention(network_inputs):
    from tools.naming import load

    naming = load()
    names = [("vpc", network_inputs["vpc"]["name"])]
    names += [("subnet", s["name"]) for s in network_inputs["subnets"].values()]
    names += [("nat_gateway", n["name"]) for n in network_inputs["nat_gateways"].values()]
    names += [("route_table", r["name"]) for r in network_inputs["route_tables"].values()]
    names += [("internet_gateway", network_inputs["internet_gateway"]["name"])]
    names += [("iam_role", network_inputs["flow_logs"]["role_name"])]
    for ir_type, name in names:
        assert naming.check_name(ir_type, name) == [], (ir_type, name)


# ---- network-alb -------------------------------------------------------------------------------

ALB = MODULES_DIR / "network-alb"


@pytest.fixture
def alb_inputs() -> dict:
    return json.loads((ALB / "examples/internet-facing/inputs.json").read_text())


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("load_balancer", "name"), "shop-dev-web-lb"),
        (("load_balancer", "name"), "internal-dev-web-alb"),
        (("load_balancer", "name"), "shop-prod-customer-portal-web-alb"),  # 33 characters
        (("load_balancer", "scheme"), "public"),
        (("load_balancer", "subnet_ids"), ["subnet-0a1b2c3d4e5f60001"]),
        (("https_listener", "ssl_policy"), "ELBSecurityPolicy-2016-08"),
        (("https_listener", "certificate_arn"), "arn:aws:iam::123456789012:server-certificate/web"),
        (("target_groups", "asg_app", "protocol"), "TCP"),
        (("target_groups", "asg_app", "health_check", "path"), "health"),
        (("access_logs", "prefix"), "/alb/"),
        (("tags", "A2IResourceId"), "x"),
    ],
)
def test_alb_contract_refuses(alb_inputs, path, value):
    target = alb_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert list(Draft202012Validator(contract(ALB)["inputs"]).iter_errors(alb_inputs))


def test_alb_example_names_are_what_the_assembly_tool_generates(alb_inputs):
    from tools.naming import load

    naming = load()
    alb = alb_inputs["load_balancer"]
    assert naming.name("alb", alb["ir_resource_id"], prefix="shop", env="dev") == alb["name"]
    # A target group is named after the workload it serves: asg_app -> shop-dev-app-tg.
    for key, tg in alb_inputs["target_groups"].items():
        component = naming.component("autoscaling_group", key)
        generated = naming.name("target_group", key, prefix="shop", env="dev", component=component)
        assert generated == tg["name"]


def test_alb_names_fit_after_hashing():
    """A long component is shortened with a hash, and the module still accepts the result."""
    from tools.naming import load

    naming = load()
    validator = Draft202012Validator(contract(ALB)["inputs"])
    name_schema = contract(ALB)["inputs"]["properties"]["load_balancer"]["properties"]["name"]
    name = naming.name("alb", "alb_customer_portal_public_web", prefix="shop", env="prod")
    assert len(name) <= 32
    assert not list(validator.evolve(schema=name_schema).iter_errors(name))


# ---- security-sg -------------------------------------------------------------------------------

SG = MODULES_DIR / "security-sg"


@pytest.fixture
def sg_inputs() -> dict:
    return json.loads((SG / "examples/three-tier/inputs.json").read_text())


def _sg_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(SG)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("group", "rule"),
    [
        ("sg_app", {"port": 22, "from_cidr": "0.0.0.0/0"}),  # internet, not internet_facing
        ("sg_app", {"port": 443, "from_cidr": "0.0.0.0/0"}),  # same, even on 443
        ("sg_alb", {"port": 8080, "from_cidr": "0.0.0.0/0"}),  # internet_facing, wrong port
        ("sg_alb", {"port": 443, "protocol": "udp", "from_cidr": "0.0.0.0/0"}),
        ("sg_db", {"port": 5432}),  # no peer
        ("sg_db", {"port": 5432, "from_group": "sg_app", "from_cidr": "10.0.0.0/16"}),  # two
        ("sg_db", {"port": 5432, "protocol": "-1", "from_group": "sg_app"}),
        ("sg_db", {"port": 0, "from_group": "sg_app"}),
        ("sg_db", {"port": 5432, "from_prefix_list": "s3"}),
    ],
)
def test_sg_contract_refuses_ingress(sg_inputs, group, rule):
    sg_inputs["security_groups"][group]["ingress"].append(rule)
    assert _sg_errors(sg_inputs)


def test_sg_contract_allows_private_ranges_and_internet_on_the_load_balancer(sg_inputs):
    sg_inputs["security_groups"]["sg_app"]["ingress"].append(
        {"port": 9090, "from_cidr": "10.0.0.0/16", "description": "Metrics from the VPC"}
    )
    assert _sg_errors(sg_inputs) == []  # the example already has 0.0.0.0/0 on 80/443 for sg_alb


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("security_groups", "sg_app", "name"), "sg-dev-app-sg"),
        (("security_groups", "sg_app", "name"), "shop-dev-app-securitygroup"),
        (("security_groups", "sg_app", "description"), "App <prod>"),
        (("tags", "A2ILinkId"), "l_x"),
    ],
)
def test_sg_contract_refuses(sg_inputs, path, value):
    target = sg_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert _sg_errors(sg_inputs)


def test_sg_example_follows_the_links_and_names(sg_inputs):
    """Every link of the three-tier IR has its rules, and names are what the naming tool makes."""
    from tools.naming import load

    naming = load()
    groups = sg_inputs["security_groups"]
    for key, group in groups.items():
        assert naming.name("security_group", key, prefix="shop", env="dev") == group["name"]
    links = {
        r["derived_from_link"]
        for g in groups.values()
        for r in g.get("ingress", []) + g.get("egress", [])
        if "derived_from_link" in r
    }
    ir = json.loads((MODULES_DIR.parent / "src/ir/examples/three_tier_web.json").read_text())
    assert links == {link["id"] for link in ir["links"]}


# ---- security-kms ------------------------------------------------------------------------------

KMS = MODULES_DIR / "security-kms"


@pytest.fixture
def kms_inputs() -> dict:
    return json.loads((KMS / "examples/three-tier/inputs.json").read_text())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("alias", "shop-dev-data"),
        ("alias", "alias/aws-dev-data"),
        ("alias", "alias/Shop_Data"),
        ("description", ""),
        ("description", "   "),
        ("service_access", ["everyone"]),
        ("service_access", ["autoscaling", "autoscaling"]),
        ("rotation_period_in_days", 30),
        ("deletion_window_in_days", 31),
    ],
)
def test_kms_contract_refuses(kms_inputs, field, value):
    kms_inputs["keys"]["kms_data"][field] = value
    assert list(Draft202012Validator(contract(KMS)["inputs"]).iter_errors(kms_inputs))


def test_kms_example_aliases_are_what_the_assembly_tool_generates(kms_inputs):
    from tools.naming import load

    naming = load()
    for key, value in kms_inputs["keys"].items():
        assert naming.name("kms_key", key, prefix="shop", env="dev") == value["alias"]


# ---- security-iam-role -------------------------------------------------------------------------

IAM = MODULES_DIR / "security-iam-role"


@pytest.fixture
def iam_inputs() -> dict:
    return json.loads((IAM / "examples/app-server/inputs.json").read_text())


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("role", "name"), "ShopAppRole"),
        (("role", "assumed_by"), "lambda"),
        (("role", "max_session_duration"), 60),
        (("access", "s3_buckets", 0, "bucket_arn"), "arn:aws:s3:::shop-dev-assets/*"),
        (("access", "s3_buckets", 0, "level"), "admin"),
        (("access", "s3_buckets", 0, "prefix"), "*"),
        (("access", "kms_keys", 0, "via_services"), []),
        (("access", "kms_keys", 0, "via_services"), ["iam"]),
        (("access", "kms_keys", 0, "key_arn"), "arn:aws:kms:us-east-1:123456789012:alias/x"),
        (
            ("access", "log_groups", 0, "log_group_arn"),
            "arn:aws:logs:us-east-1:123456789012:log-group:*",
        ),
        (("tags", "A2IResourceId"), "x"),
    ],
)
def test_iam_contract_refuses(iam_inputs, path, value):
    target = iam_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert list(Draft202012Validator(contract(IAM)["inputs"]).iter_errors(iam_inputs))


def test_iam_example_name_is_what_the_assembly_tool_generates(iam_inputs):
    from tools.naming import load

    role = iam_inputs["role"]
    assert load().name("iam_role", role["ir_resource_id"], prefix="shop", env="dev") == role["name"]


# ---- storage-s3 --------------------------------------------------------------------------------

S3 = MODULES_DIR / "storage-s3"


def _s3_example(name: str) -> dict:
    return json.loads((S3 / f"examples/{name}/inputs.json").read_text())


def _s3_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(S3)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("example", "change"),
    [
        ("assets", lambda i: i["bucket"].update(name="shop-assets")),
        ("assets", lambda i: i.pop("kms_key_arn")),  # data bucket without a key
        ("assets", lambda i: i.update(kms_key_arn="alias/shop-dev-data")),
        ("assets", lambda i: i["bucket"].update(versioning=False)),
        ("assets", lambda i: i["bucket"].update(purpose="archive")),
        ("assets", lambda i: i["access_logging"].update(target_prefix="s3/assets")),  # no "/"
        ("assets", lambda i: i["retention"].update(transition_to_standard_ia_days=7)),
        ("log-bucket", lambda i: i.update(kms_key_arn=_s3_example("assets")["kms_key_arn"])),
        ("log-bucket", lambda i: i["bucket"].update(purpose="static_assets")),
        (
            "log-bucket",
            lambda i: i.update(access_logging={"target_bucket": "x-y", "target_prefix": "a/"}),
        ),
        ("log-bucket", lambda i: i["log_delivery"].update(alb_prefixes=["/AWSLogs/"])),
        ("log-bucket", lambda i: i["tags"].update(Name="x")),
    ],
)
def test_s3_contract_refuses(example, change):
    inputs = _s3_example(example)
    change(inputs)
    assert _s3_errors(inputs)


def test_s3_log_bucket_may_switch_versioning_off():
    inputs = _s3_example("log-bucket")
    inputs["bucket"]["versioning"] = False
    assert _s3_errors(inputs) == []


def test_s3_example_names_are_what_the_assembly_tool_generates():
    from tools.naming import load

    naming = load()
    for example in ("assets", "log-bucket"):
        bucket = _s3_example(example)["bucket"]
        generated = naming.name(
            "s3_bucket",
            bucket["ir_resource_id"],
            prefix="shop",
            env="dev",
            account_id="123456789012",
            region="us-east-1",
        )
        assert generated == bucket["name"]


# ---- data-rds ----------------------------------------------------------------------------------

RDS = MODULES_DIR / "data-rds"


@pytest.fixture
def rds_inputs() -> dict:
    return json.loads((RDS / "examples/postgres/inputs.json").read_text())


def _rds_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(RDS)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "1shop-dev-main-rds"),
        ("engine", "unknown"),
        ("engine_version", "11"),
        ("engine_version", "8.0"),  # a MySQL version for PostgreSQL
        ("master_username", "postgres"),
        ("backup_retention_days", 0),
        ("monitoring_interval", 0),
        ("allocated_storage_gb", 10),
        ("port", 80),
    ],
)
def test_rds_contract_refuses(rds_inputs, field, value):
    rds_inputs["database"][field] = value
    assert _rds_errors(rds_inputs)


def test_rds_contract_requires_multi_az_and_protection_in_prod(rds_inputs):
    rds_inputs["tags"]["Environment"] = "prod"
    assert _rds_errors(rds_inputs) == []  # the example is Multi-AZ and protected by default
    rds_inputs["database"]["multi_az"] = False
    assert _rds_errors(rds_inputs)
    rds_inputs["database"]["multi_az"] = True
    rds_inputs["database"]["deletion_protection"] = False
    assert _rds_errors(rds_inputs)


def test_rds_contract_accepts_mysql(rds_inputs):
    rds_inputs["database"].update(engine="mysql", engine_version="8.0.39")
    assert _rds_errors(rds_inputs) == []


def test_rds_example_name_is_what_the_assembly_tool_generates(rds_inputs):
    from tools.naming import load

    db = rds_inputs["database"]
    assert load().name("rds_instance", db["ir_resource_id"], prefix="shop", env="dev") == db["name"]


# ---- compute-asg -------------------------------------------------------------------------------

ASG = MODULES_DIR / "compute-asg"


@pytest.fixture
def asg_inputs() -> dict:
    return json.loads((ASG / "examples/app-servers/inputs.json").read_text())


def _asg_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(ASG)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("autoscaling_group", "name"), "shop-dev-app-group"),
        (("autoscaling_group", "launch_template_name"), "shop-dev-app-template"),
        (("autoscaling_group", "max_size"), 0),
        (("autoscaling_group", "cpu_target_percent"), 95),
        (("instance", "os"), "unknown"),
        (("instance", "ami_id"), "ubuntu-24.04"),
        (("instance", "root_volume_size_gb"), 4),
        (("instance_profile_name",), "arn:aws:iam::123456789012:instance-profile/x"),
        (("target_group_arns",), ["arn:aws:elasticloadbalancing:us-east-1:123456789012:x"]),
    ],
)
def test_asg_contract_refuses(asg_inputs, path, value):
    target = asg_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert _asg_errors(asg_inputs)


def test_asg_contract_refuses_windows_on_graviton(asg_inputs):
    asg_inputs["instance"].update(os="windows", instance_type="t4g.medium")
    assert _asg_errors(asg_inputs)
    asg_inputs["instance"]["instance_type"] = "t3.medium"
    assert _asg_errors(asg_inputs) == []


def test_asg_example_matches_the_ir_and_the_naming_tool(asg_inputs):
    """Sizes and instance come from asg_app; names are what the naming tool makes."""
    from tools.naming import load

    naming = load()
    group = asg_inputs["autoscaling_group"]
    ir = json.loads((MODULES_DIR.parent / "src/ir/examples/three_tier_web.json").read_text())
    asg = next(r for r in ir["resources"] if r["id"] == group["ir_resource_id"])
    props = asg["properties"]
    assert (group["min_size"], group["max_size"]) == (props["min_size"], props["max_size"])
    assert asg_inputs["instance"]["instance_type"] == props["instance_type"]
    assert asg_inputs["instance"]["os"] == props["os"]
    assert naming.name("autoscaling_group", asg["id"], prefix="shop", env="dev") == group["name"]
    component = naming.component("autoscaling_group", asg["id"])
    lt = naming.name("launch_template", asg["id"], prefix="shop", env="dev", component=component)
    assert lt == group["launch_template_name"]


# ---- compute-ec2 -------------------------------------------------------------------------------

EC2 = MODULES_DIR / "compute-ec2"


@pytest.fixture
def ec2_inputs() -> dict:
    return json.loads((EC2 / "examples/bastion/inputs.json").read_text())


def _ec2_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(EC2)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "bastion-host"),
        ("os", "unknown"),
        ("count", 0),
        ("count", 51),
        ("ami_id", "al2023"),
        ("root_volume_size_gb", 4),
        ("termination_protection", "yes"),
    ],
)
def test_ec2_contract_refuses(ec2_inputs, field, value):
    ec2_inputs["instance"][field] = value
    assert _ec2_errors(ec2_inputs)


def test_ec2_contract_refuses_windows_on_graviton(ec2_inputs):
    ec2_inputs["instance"]["os"] = "windows"  # the example is a t4g.micro
    assert _ec2_errors(ec2_inputs)


def test_ec2_example_name_is_what_the_assembly_tool_generates(ec2_inputs):
    from tools.naming import load

    inst = ec2_inputs["instance"]
    generated = load().name("ec2_instance", inst["ir_resource_id"], prefix="shop", env="dev")
    assert generated == inst["name"]


# ---- obs-cloudwatch ----------------------------------------------------------------------------

OBS = MODULES_DIR / "obs-cloudwatch"


@pytest.fixture
def obs_inputs() -> dict:
    return json.loads((OBS / "examples/three-tier/inputs.json").read_text())


def _obs_errors(inputs: dict) -> list:
    return list(Draft202012Validator(contract(OBS)["inputs"]).iter_errors(inputs))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "/shop-app-logs"),
        ("retention_days", 100),
        ("deletion_protection", "no"),
    ],
)
def test_obs_contract_refuses_log_group(obs_inputs, field, value):
    obs_inputs["log_groups"]["log_app"][field] = value
    assert _obs_errors(obs_inputs)


@pytest.mark.parametrize(
    ("alarm", "field", "value"),
    [
        ("alarm_app_cpu", "name", "app-cpu"),
        ("alarm_app_cpu", "description", " "),
        ("alarm_app_cpu", "threshold", -1),
        ("alarm_app_cpu", "statistic", "p99"),
        ("alarm_app_cpu", "period", 90),
        ("alarm_app_cpu", "treat_missing_data", "zero"),
        ("alarm_db_storage", "metric", "HealthyHostCount"),
    ],
)
def test_obs_contract_refuses_alarm(obs_inputs, alarm, field, value):
    obs_inputs["alarms"][alarm][field] = value
    assert _obs_errors(obs_inputs)


def test_obs_contract_refuses_a_target_id_of_the_wrong_kind(obs_inputs):
    obs_inputs["alarms"]["alarm_app_cpu"]["target"]["id"] = "i-0123456789abcdef0"
    assert _obs_errors(obs_inputs)


def test_obs_contract_refuses_a_target_group_alarm_without_its_load_balancer(obs_inputs):
    del obs_inputs["alarms"]["alarm_app_unhealthy"]["target"]["load_balancer_arn"]
    assert _obs_errors(obs_inputs)


def test_obs_contract_refuses_a_load_balancer_on_other_targets(obs_inputs):
    lb = obs_inputs["alarms"]["alarm_app_unhealthy"]["target"]["load_balancer_arn"]
    obs_inputs["alarms"]["alarm_app_cpu"]["target"]["load_balancer_arn"] = lb
    assert _obs_errors(obs_inputs)


def test_obs_contract_refuses_a_topic_that_is_not_sns(obs_inputs):
    obs_inputs["alarm_topic_arns"] = ["arn:aws:sqs:us-east-1:123456789012:shop-dev-alerts"]
    assert _obs_errors(obs_inputs)


def test_obs_example_matches_the_three_tier_ir_and_naming(obs_inputs):
    """Alarm targets are resources of the three-tier IR, named as their modules name them."""
    from tools.naming import load

    naming = load()
    ir = json.loads((MODULES_DIR.parent / "src/ir/examples/three_tier_web.json").read_text())
    ir_types = {r["id"]: r["type"] for r in ir["resources"]}

    for key, group in obs_inputs["log_groups"].items():
        assert group["ir_resource_id"] == key
        name = naming.name("cloudwatch_log_group", key, prefix="shop", env="dev")
        assert name == group["name"]

    for key, alarm in obs_inputs["alarms"].items():
        assert alarm["ir_resource_id"] == key
        assert naming.name("cloudwatch_alarm", key, prefix="shop", env="dev") == alarm["name"]

    targets = {a["target"]["type"]: a["target"]["id"] for a in obs_inputs["alarms"].values()}
    assert ir_types["asg_app"] == "autoscaling_group"
    assert targets["autoscaling_group"] == naming.name(
        "autoscaling_group", "asg_app", prefix="shop", env="dev"
    )
    assert ir_types["rds_main"] == "rds_instance"
    assert targets["rds_instance"] == naming.name(
        "rds_instance", "rds_main", prefix="shop", env="dev"
    )
    assert ir_types["alb_web"] == "alb"
    alb_name = naming.name("alb", "alb_web", prefix="shop", env="dev")
    assert f":loadbalancer/app/{alb_name}/" in targets["alb"]
