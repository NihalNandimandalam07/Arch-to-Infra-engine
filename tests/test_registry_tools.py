"""The registry_lookup and kb_search tools (src/tools/registry.py, src/tools/kb_search.py)."""

import importlib.util
import json
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from tools.kb_search import KB_SEARCH_SPEC, kb_search
from tools.registry import (
    REGISTRY_LOOKUP_SPEC,
    Registry,
    RegistryError,
    registry_lookup,
)

ROOT = Path(__file__).resolve().parent.parent
BUCKET = "a2i-registry-123456789012-us-east-1"
NOW = "2026-12-23T10:00:00Z"

# The index is built by the real publish script from the real modules, so reader and writer
# can never drift apart unnoticed.
_spec = importlib.util.spec_from_file_location(
    "publish_modules", ROOT / "scripts/publish_modules.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["publish_modules"] = pm
_spec.loader.exec_module(pm)


@pytest.fixture(scope="module")
def index() -> dict:
    modules = pm.load_modules(ROOT / "modules", BUCKET, "us-east-1")
    return pm.build_index(modules, None, BUCKET, "us-east-1", NOW)


@pytest.fixture
def registry(index) -> Registry:
    return Registry(json.loads(json.dumps(index)))


def _example(name: str) -> dict:
    return json.loads(next((ROOT / "modules" / name).glob("examples/*/inputs.json")).read_text())


# ---- loading -----------------------------------------------------------------------------------


def test_every_published_module_is_offered(registry):
    names = sorted(p.parent.name for p in (ROOT / "modules").glob("*/module.json"))
    assert registry.modules() == names


def test_loads_from_s3(index):
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        s3.put_object(Bucket=BUCKET, Key="registry/index.json", Body=json.dumps(index).encode())
        reg = Registry.from_s3(BUCKET, s3=s3)
    assert reg.get("security-kms").version == "1.1.0"


def test_loads_from_a_file(index, tmp_path):
    path = tmp_path / "index.json"
    path.write_text(json.dumps(index))
    assert Registry.from_file(path).get("data-rds").name == "data-rds"


def test_refuses_an_index_format_it_does_not_know(index):
    bad = {**index, "index_version": 2}
    with pytest.raises(RegistryError, match="index_version 2"):
        Registry(bad)


def test_refuses_an_index_with_unknown_ir_types(index):
    bad = json.loads(json.dumps(index))
    bad["modules"]["data-rds"]["versions"]["1.0.0"]["ir_types"] = ["aurora_cluster"]
    with pytest.raises(RegistryError, match="unknown IR types"):
        Registry(bad)


# ---- questions ---------------------------------------------------------------------------------


def test_get_returns_the_latest_version_with_its_exact_source(registry):
    rds = registry.get("data-rds")
    assert rds.version == "1.0.0"
    assert rds.source == (
        f"s3::https://{BUCKET}.s3.us-east-1.amazonaws.com/modules/data-rds/1.0.0.zip"
    )
    assert rds.ir_types == ("rds_instance",)
    assert "database" in rds.inputs["required"]


def test_unknown_module_and_version_are_explained(registry):
    with pytest.raises(RegistryError, match="no module named 'aurora'.*data-rds"):
        registry.get("aurora")
    with pytest.raises(RegistryError, match=r"no version 9.9.9; published: 1.0.0"):
        registry.get("data-rds", "9.9.9")


@pytest.mark.parametrize(
    ("ir_type", "modules"),
    [
        ("rds_instance", ["data-rds"]),
        ("vpc", ["network-vpc"]),
        ("alb", ["network-alb"]),
        ("autoscaling_group", ["compute-asg"]),
        ("ec2_instance", ["compute-ec2"]),
        ("cloudwatch_alarm", ["obs-cloudwatch"]),
        ("kms_key", ["security-kms"]),
    ],
)
def test_for_ir_type(registry, ir_type, modules):
    assert [m.name for m in registry.for_ir_type(ir_type)] == modules


def test_for_ir_type_refuses_unknown_types(registry):
    with pytest.raises(RegistryError, match="not an IR resource type"):
        registry.for_ir_type("lambda_function_url")


def test_find_source_is_an_exact_match(registry):
    rds = registry.get("data-rds")
    assert registry.find_source(rds.source) is rds
    assert registry.find_source(rds.source.replace("1.0.0", "1.0.1")) is None
    assert registry.find_source(rds.source + "?ref=main") is None
    assert registry.find_source(rds.source.replace(BUCKET, "evil-bucket")) is None


def test_a_withdrawn_module_is_not_offered_but_old_versions_still_resolve(index):
    data = json.loads(json.dumps(index))
    data["modules"]["compute-ec2"]["withdrawn"] = True
    reg = Registry(data)
    assert "compute-ec2" not in reg.modules()
    assert reg.for_ir_type("ec2_instance") == []
    with pytest.raises(RegistryError, match="withdrawn"):
        reg.get("compute-ec2")
    old = reg.get("compute-ec2", "1.0.0")
    assert old.withdrawn is True and reg.find_source(old.source) is old


# ---- validating a module call ------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(p.parent.name for p in ROOT.glob("modules/*/module.json")))
def test_every_example_passes_validate_inputs(registry, name):
    assert registry.get(name).validate_inputs(_example(name)) == []


def test_validate_inputs_points_at_each_problem(registry):
    inputs = _example("data-rds")
    inputs["database"]["engine"] = "oracle"
    del inputs["tags"]
    problems = registry.get("data-rds").validate_inputs(inputs)
    paths = [p["path"] for p in problems]
    assert "(top level)" in paths  # tags is required
    assert any(p["path"] == "database.engine" for p in problems)
    assert any("'tags' is a required property" in p["message"] for p in problems)


# ---- the registry_lookup tool ------------------------------------------------------------------


def test_lookup_by_ir_type_lists_candidates_without_schemas(registry):
    out = registry_lookup(registry, ir_type="rds_instance")
    assert out["modules"] == [
        {
            "module": "data-rds",
            "version": "1.0.0",
            "ir_types": ["rds_instance"],
            "description": registry.get("data-rds").description,
        }
    ]
    assert "inputs_schema" not in json.dumps(out)


def test_lookup_by_module_gives_everything_needed_to_call_it(registry):
    out = registry_lookup(registry, module="security-kms")
    assert out["version"] == "1.1.0" and out["available_versions"] == ["1.1.0"]
    assert out["source"].endswith("/modules/security-kms/1.1.0.zip")
    assert out["required_inputs"] == out["inputs_schema"]["required"]
    assert out["secure_defaults"] and out["outputs"]
    json.dumps(out)  # JSON-ready for the agent


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({}, "bad_request"),
        ({"module": "data-rds", "ir_type": "rds_instance"}, "bad_request"),
        ({"ir_type": "rds_instance", "version": "1.0.0"}, "bad_request"),
        ({"module": "aurora"}, "unknown_module"),
        ({"module": "data-rds", "version": "2.0.0"}, "unknown_version"),
        ({"ir_type": "aurora_cluster"}, "unknown_ir_type"),
    ],
)
def test_lookup_returns_errors_the_agent_can_act_on(registry, kwargs, code):
    out = registry_lookup(registry, **kwargs)
    assert out["error"] == code and out["message"]


def test_lookup_for_a_type_no_module_builds(registry):
    # A valid IR type without an approved module yet: an honest empty answer, not an error.
    uncovered = sorted(
        t
        for t in pm._ir_types()
        if not any(t in registry.get(m).ir_types for m in registry.modules())
    )
    if not uncovered:
        pytest.skip("every IR type has a module")
    out = registry_lookup(registry, ir_type=uncovered[0])
    assert out["modules"] == [] and "No approved module" in out["note"]


def test_tool_specs_are_valid_json_schemas():
    from jsonschema import Draft202012Validator

    for spec in (REGISTRY_LOOKUP_SPEC, KB_SEARCH_SPEC):
        Draft202012Validator.check_schema(spec["input_schema"])
        assert spec["name"] and spec["description"]


# ---- the kb_search tool ------------------------------------------------------------------------


class FakeRuntime:
    """Stands in for bedrock-agent-runtime: records the request, returns canned results."""

    def __init__(self, results):
        self.results = results
        self.requests = []

    def retrieve(self, **kw):
        self.requests.append(kw)
        return {"retrievalResults": self.results}


def _hit(module, score, text="text", version="1.0.0", ir_types=None, quoted=True):
    types = ir_types or ["x"]
    return {
        "score": score,
        "content": {"text": text},
        "metadata": {
            "module": module,
            "version": version,
            # Bedrock returns list metadata as JSON-quoted strings
            "ir_types": [f'"{t}"' for t in types] if quoted else types,
        },
    }


def test_search_groups_passages_by_module_best_first():
    rt = FakeRuntime(
        [
            _hit("compute-ec2", 0.60, "ec2 b"),
            _hit("compute-asg", 0.71, "asg a"),
            _hit("compute-ec2", 0.69, "ec2 a", ir_types=["ec2_instance"]),
        ]
    )
    out = kb_search("servers that scale", kb_id="KB1", client=rt)
    assert [m["module"] for m in out["modules"]] == ["compute-asg", "compute-ec2"]
    ec2 = out["modules"][1]
    assert ec2["best_score"] == 0.69
    assert [p["excerpt"] for p in ec2["passages"]] == ["ec2 a", "ec2 b"]
    assert rt.requests[0]["knowledgeBaseId"] == "KB1"
    assert rt.requests[0]["retrievalConfiguration"] == {
        "vectorSearchConfiguration": {"numberOfResults": 5}
    }


def test_search_with_ir_type_filters_on_metadata():
    rt = FakeRuntime([_hit("data-rds", 0.6, ir_types=["rds_instance"])])
    out = kb_search("backups", kb_id="KB1", client=rt, ir_type="rds_instance", max_results=3)
    assert rt.requests[0]["retrievalConfiguration"]["vectorSearchConfiguration"] == {
        "numberOfResults": 3,
        "filter": {"listContains": {"key": "ir_types", "value": "rds_instance"}},
    }
    assert out["ir_type"] == "rds_instance"


def test_search_reads_quoted_and_plain_metadata(registry):
    for quoted in (True, False):
        rt = FakeRuntime([_hit("network-alb", 0.7, ir_types=["alb"], quoted=quoted)])
        out = kb_search("load balancer", kb_id="KB1", client=rt)
        assert out["modules"][0]["module"] == "network-alb"


def test_search_strips_the_generated_header_and_shortens_excerpts():
    long = "<!-- data-rds 1.0.0: generated by scripts/publish_modules.py -->\n" + "word " * 400
    out = kb_search("db", kb_id="KB1", client=FakeRuntime([_hit("data-rds", 0.5, long)]))
    excerpt = out["modules"][0]["passages"][0]["excerpt"]
    assert not excerpt.startswith("<!--") and excerpt.endswith("…") and len(excerpt) <= 700


def test_search_drops_passages_the_registry_does_not_offer(index):
    data = json.loads(json.dumps(index))
    data["modules"]["compute-ec2"]["withdrawn"] = True
    reg = Registry(data)
    rt = FakeRuntime(
        [
            _hit("data-rds", 0.8),
            _hit("compute-ec2", 0.7),  # withdrawn
            _hit("aurora", 0.6),  # not in the registry
            _hit("security-kms", 0.5, version="1.0.0"),  # an older version's document
            _hit("security-kms", 0.4, version="1.1.0"),
        ]
    )
    out = kb_search("anything", kb_id="KB1", client=rt, registry=reg)
    assert [m["module"] for m in out["modules"]] == ["data-rds", "security-kms"]
    assert out["dropped"] == 3


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"query": "   "}, "bad_request"),
        ({"query": "x" * 1001}, "bad_request"),
        ({"query": "db", "max_results": 0}, "bad_request"),
        ({"query": "db", "max_results": 11}, "bad_request"),
        ({"query": "db", "ir_type": "aurora_cluster"}, "unknown_ir_type"),
    ],
)
def test_search_refuses_bad_requests_without_calling_bedrock(kwargs, code):
    rt = FakeRuntime([])
    out = kb_search(kb_id="KB1", client=rt, **kwargs)
    assert out["error"] == code and rt.requests == []


def test_search_with_no_results():
    out = kb_search("quantum computer", kb_id="KB1", client=FakeRuntime([]))
    assert out["modules"] == [] and out["dropped"] == 0
