"""scripts/publish_modules.py: checks, reproducible zips, the index and safe publishing."""

import hashlib
import importlib.util
import json
import shutil
import sys
import zipfile
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "publish_modules", ROOT / "scripts/publish_modules.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["publish_modules"] = pm  # dataclasses look their module up here
_spec.loader.exec_module(pm)

BUCKET = "a2i-registry-123456789012-us-east-1"
REGION = "us-east-1"
NOW = "2026-12-23T10:00:00Z"
ALL = sorted(p.parent.name for p in (ROOT / "modules").glob("*/module.json"))


@pytest.fixture
def modules_dir(tmp_path) -> Path:
    """A copy of two real modules, safe to edit."""
    out = tmp_path / "modules"
    for name in ("security-kms", "data-rds"):
        shutil.copytree(
            ROOT / "modules" / name,
            out / name,
            ignore=shutil.ignore_patterns(".terraform", ".terraform.lock.hcl"),
        )
    return out


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket=BUCKET)
        yield client


def _registry(s3) -> "pm.Registry":
    return pm.Registry(BUCKET, REGION, s3=s3)


def _publish(modules_dir: Path, s3, now: str = NOW) -> "pm.Plan":
    modules = pm.load_modules(modules_dir, BUCKET, REGION)
    p = pm.plan(modules, _registry(s3), REGION, now)
    pm.publish(p, _registry(s3))
    return p


def _keys(s3) -> set[str]:
    return {o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}


def _bump(path: Path, version: str) -> None:
    c = json.loads((path / "module.json").read_text())
    c["version"] = version
    (path / "module.json").write_text(json.dumps(c, indent=2) + "\n")


# ---- every real module passes ------------------------------------------------------------------


@pytest.mark.parametrize("name", ALL)
def test_every_module_passes_the_publish_checks(name):
    assert pm.check_module(ROOT / "modules" / name, pm._ir_types()) == []


# ---- checks refuse what can't be published -----------------------------------------------------


def _problems(path: Path) -> list[str]:
    return pm.check_module(path, pm._ir_types())


def test_refuses_a_name_that_differs_from_the_folder(modules_dir):
    kms = modules_dir / "security-kms"
    c = json.loads((kms / "module.json").read_text())
    c["name"] = "security-keys"
    (kms / "module.json").write_text(json.dumps(c))
    assert any("differs from the folder" in p for p in _problems(kms))


def test_refuses_a_version_that_is_not_semver(modules_dir):
    _bump(modules_dir / "security-kms", "1.1")
    assert any("not semver" in p for p in _problems(modules_dir / "security-kms"))


def test_refuses_a_missing_file(modules_dir):
    (modules_dir / "data-rds" / "outputs.tf").unlink()
    assert _problems(modules_dir / "data-rds") == ["missing outputs.tf"]


def test_refuses_an_unknown_ir_type(modules_dir):
    rds = modules_dir / "data-rds"
    c = json.loads((rds / "module.json").read_text())
    c["ir_types"] = ["aurora_cluster"]
    (rds / "module.json").write_text(json.dumps(c))
    assert any("ir_types" in p for p in _problems(rds))


def test_refuses_a_provider_constraint_that_differs_from_versions_tf(modules_dir):
    rds = modules_dir / "data-rds"
    c = json.loads((rds / "module.json").read_text())
    c["terraform"]["providers"]["aws"] = ">= 5.0"
    (rds / "module.json").write_text(json.dumps(c))
    assert any("providers.aws differs" in p for p in _problems(rds))


def test_refuses_an_example_that_breaks_the_contract(modules_dir):
    ex = modules_dir / "data-rds" / "examples" / "postgres" / "inputs.json"
    ex = ex if ex.exists() else next((modules_dir / "data-rds").glob("examples/*/inputs.json"))
    inputs = json.loads(ex.read_text())
    inputs["database"]["engine"] = "oracle"
    ex.write_text(json.dumps(inputs))
    assert any("breaks the contract" in p for p in _problems(modules_dir / "data-rds"))


def test_one_bad_module_stops_every_module(modules_dir):
    (modules_dir / "data-rds" / "README.md").unlink()
    with pytest.raises(pm.PublishError, match="data-rds: missing README.md"):
        pm.load_modules(modules_dir, BUCKET, REGION)


# ---- the zip -----------------------------------------------------------------------------------


def test_the_zip_is_reproducible(modules_dir):
    rds = modules_dir / "data-rds"
    first = pm.build_zip(rds)
    (rds / "main.tf").touch()  # a new timestamp, same content
    assert pm.build_zip(rds) == first


def test_the_zip_changes_when_a_file_changes(modules_dir):
    rds = modules_dir / "data-rds"
    first = pm.build_zip(rds)
    (rds / "main.tf").write_text((rds / "main.tf").read_text() + "\n# changed\n")
    assert pm.build_zip(rds) != first


def test_the_zip_holds_only_the_module_files(modules_dir):
    rds = modules_dir / "data-rds"
    (rds / ".terraform").mkdir()
    (rds / ".terraform" / "junk").write_text("x")
    names = zipfile.ZipFile(__import__("io").BytesIO(pm.build_zip(rds))).namelist()
    assert names == sorted(names)
    assert set(names) == {
        "README.md",
        "main.tf",
        "module.json",
        "outputs.tf",
        "variables.tf",
        "versions.tf",
    }


# ---- the index and the Knowledge Base documents ------------------------------------------------


def test_the_index_lists_every_module_with_its_source_and_hash():
    modules = pm.load_modules(ROOT / "modules", BUCKET, REGION)
    index = pm.build_index(modules, None, BUCKET, REGION, NOW)
    assert sorted(index["modules"]) == ALL
    for m in modules:
        entry = index["modules"][m.name]
        assert entry["latest"] == m.version and entry["withdrawn"] is False
        v = entry["versions"][m.version]
        assert v["source"] == (
            f"s3::https://{BUCKET}.s3.{REGION}.amazonaws.com/modules/{m.name}/{m.version}.zip"
        )
        assert v["sha256"] == hashlib.sha256(m.zip_bytes).hexdigest()
        assert v["inputs"] == m.contract["inputs"]
    assert index["ir_type_index"]["rds_instance"] == ["data-rds"]
    assert index["ir_type_index"]["cloudwatch_alarm"] == ["obs-cloudwatch"]


def test_the_kb_document_has_the_readme_and_examples():
    rds = pm.build(ROOT / "modules" / "data-rds", BUCKET, REGION)
    assert "Module: data-rds | Version: 1.0.0 | IR types: rds_instance" in rds.kb_doc
    assert (ROOT / "modules/data-rds/README.md").read_text().strip() in rds.kb_doc
    assert "## Example inputs" in rds.kb_doc and '"engine"' in rds.kb_doc
    assert rds.kb_metadata == {
        "metadataAttributes": {
            "module": "data-rds",
            "version": "1.0.0",
            "ir_types": ["rds_instance"],
        }
    }


# ---- publishing --------------------------------------------------------------------------------


def test_first_publish_uploads_zips_documents_and_index(modules_dir, s3):
    p = _publish(modules_dir, s3)
    assert len(p.new) == 2 and not p.conflicts
    assert _keys(s3) == {
        "modules/security-kms/1.1.0.zip",
        "modules/data-rds/1.0.0.zip",
        "kb/security-kms.md",
        "kb/security-kms.md.metadata.json",
        "kb/data-rds.md",
        "kb/data-rds.md.metadata.json",
        "registry/index.json",
    }
    index = json.loads(s3.get_object(Bucket=BUCKET, Key="registry/index.json")["Body"].read())
    zip_bytes = s3.get_object(Bucket=BUCKET, Key="modules/data-rds/1.0.0.zip")["Body"].read()
    assert index["modules"]["data-rds"]["versions"]["1.0.0"]["sha256"] == (
        hashlib.sha256(zip_bytes).hexdigest()
    )


def test_publishing_again_changes_nothing(modules_dir, s3):
    _publish(modules_dir, s3)
    before = s3.list_object_versions(Bucket=BUCKET)["Versions"]
    p = _publish(modules_dir, s3, now="2026-12-24T10:00:00Z")
    assert not p.new and len(p.unchanged) == 2
    assert not p.kb_put and not p.kb_delete and not p.index_changed
    assert s3.list_object_versions(Bucket=BUCKET)["Versions"] == before


def test_a_changed_module_without_a_new_version_uploads_nothing(modules_dir, s3):
    _publish(modules_dir, s3)
    before = s3.list_object_versions(Bucket=BUCKET)["Versions"]
    main = modules_dir / "data-rds" / "main.tf"
    main.write_text(main.read_text() + "\n# changed\n")

    with pytest.raises(pm.PublishError, match="data-rds 1.0.0 is already published"):
        _publish(modules_dir, s3)
    assert s3.list_object_versions(Bucket=BUCKET)["Versions"] == before


def test_a_new_version_is_added_and_the_old_one_kept(modules_dir, s3):
    _publish(modules_dir, s3)
    main = modules_dir / "data-rds" / "main.tf"
    main.write_text(main.read_text() + "\n# changed\n")
    _bump(modules_dir / "data-rds", "1.0.1")

    p = _publish(modules_dir, s3, now="2026-12-24T10:00:00Z")
    assert [m.version for m in p.new] == ["1.0.1"]
    index = json.loads(s3.get_object(Bucket=BUCKET, Key="registry/index.json")["Body"].read())
    rds = index["modules"]["data-rds"]
    assert sorted(rds["versions"]) == ["1.0.0", "1.0.1"] and rds["latest"] == "1.0.1"
    assert rds["versions"]["1.0.0"]["published_at"] == NOW  # the old entry is untouched
    assert "modules/data-rds/1.0.0.zip" in _keys(s3)


def test_a_removed_module_is_withdrawn_but_still_installable(modules_dir, s3):
    _publish(modules_dir, s3)
    shutil.rmtree(modules_dir / "data-rds")

    p = _publish(modules_dir, s3, now="2026-12-24T10:00:00Z")
    assert p.kb_delete == ["kb/data-rds.md", "kb/data-rds.md.metadata.json"]
    index = json.loads(s3.get_object(Bucket=BUCKET, Key="registry/index.json")["Body"].read())
    assert index["modules"]["data-rds"]["withdrawn"] is True
    assert "rds_instance" not in index["ir_type_index"]
    assert "modules/data-rds/1.0.0.zip" in _keys(s3)


def test_zips_are_uploaded_create_only(modules_dir, s3):
    """If another publish wins the race, S3 refuses the upload instead of replacing the zip."""
    modules = pm.load_modules(modules_dir, BUCKET, REGION)
    p = pm.plan(modules, _registry(s3), REGION, NOW)  # both zips look new ...
    s3.put_object(Bucket=BUCKET, Key="modules/security-kms/1.1.0.zip", Body=b"someone else's")

    with pytest.raises(pm.PublishError, match="published by someone else meanwhile"):
        pm.publish(p, _registry(s3))
    body = s3.get_object(Bucket=BUCKET, Key="modules/security-kms/1.1.0.zip")["Body"].read()
    assert body == b"someone else's"
    assert "registry/index.json" not in _keys(s3)


def test_an_index_that_lists_a_missing_zip_stops_publishing(modules_dir, s3):
    _publish(modules_dir, s3)
    s3.delete_object(Bucket=BUCKET, Key="modules/data-rds/1.0.0.zip")  # moto has no bucket policy

    with pytest.raises(pm.PublishError, match="lists data-rds 1.0.0 but its zip is missing"):
        _publish(modules_dir, s3)


# ---- the command line --------------------------------------------------------------------------


def test_dry_run_writes_locally_and_uploads_nothing(modules_dir, s3, tmp_path, capsys):
    out = tmp_path / "out"
    code = pm.main(
        ["--dry-run", "--bucket", BUCKET, "--out", str(out), "--modules-dir", str(modules_dir)]
    )
    assert code == 0
    assert _keys(s3) == set()
    assert (out / "modules/data-rds/1.0.0.zip").is_file()
    assert (out / "registry/index.json").is_file()
    assert "new (would upload)" in capsys.readouterr().out


def test_dry_run_works_offline(modules_dir, tmp_path):
    out = tmp_path / "out"
    assert pm.main(["--dry-run", "--out", str(out), "--modules-dir", str(modules_dir)]) == 0
    index = json.loads((out / "registry/index.json").read_text())
    assert index["bucket"] == "<registry-bucket>"


def test_publishing_needs_a_bucket(modules_dir):
    with pytest.raises(SystemExit):
        pm.main(["--modules-dir", str(modules_dir)])


# ---- the Knowledge Base sync -------------------------------------------------------------------


class FakeAgent:
    """Stands in for the bedrock-agent client: returns the given job states in turn."""

    def __init__(self, *states):
        self.states = list(states)
        self.started = []

    def _job(self):
        status, stats, reasons = self.states.pop(0)
        return {
            "ingestionJob": {
                "ingestionJobId": "JOB1",
                "status": status,
                "statistics": stats,
                "failureReasons": reasons,
            }
        }

    def start_ingestion_job(self, **kw):
        self.started.append(kw)
        return self._job()

    def get_ingestion_job(self, **kw):
        assert kw == {"knowledgeBaseId": "KB1", "dataSourceId": "DS1", "ingestionJobId": "JOB1"}
        return self._job()


OK_STATS = {"numberOfDocumentsScanned": 10, "numberOfNewDocumentsIndexed": 10}


def test_sync_waits_until_the_job_completes():
    agent = FakeAgent(("STARTING", {}, []), ("IN_PROGRESS", {}, []), ("COMPLETE", OK_STATS, []))
    job = pm.sync_knowledge_base(agent, "KB1", "DS1", sleep=lambda s: None)
    assert job["status"] == "COMPLETE"
    assert agent.started[0]["knowledgeBaseId"] == "KB1"
    assert agent.started[0]["dataSourceId"] == "DS1"
    assert "new 10" in pm.sync_report(job) and "failed 0" in pm.sync_report(job)


def test_sync_fails_when_any_document_fails():
    """A job can be COMPLETE with every document failed (the console trial's KMS error)."""
    agent = FakeAgent(
        ("COMPLETE", {"numberOfDocumentsFailed": 10}, ["not authorized to perform: kms:Decrypt"])
    )
    with pytest.raises(pm.PublishError, match="10 failed documents.*kms:Decrypt"):
        pm.sync_knowledge_base(agent, "KB1", "DS1", sleep=lambda s: None)


def test_sync_fails_when_the_job_fails():
    agent = FakeAgent(("STARTING", {}, []), ("FAILED", {}, ["boom"]))
    with pytest.raises(pm.PublishError, match="ended FAILED"):
        pm.sync_knowledge_base(agent, "KB1", "DS1", sleep=lambda s: None)


def test_sync_gives_up_after_the_timeout():
    agent = FakeAgent(*[("IN_PROGRESS", {}, [])] * 5)
    with pytest.raises(pm.PublishError, match="still IN_PROGRESS"):
        pm.sync_knowledge_base(agent, "KB1", "DS1", timeout_s=20, poll_s=10, sleep=lambda s: None)


def test_kb_id_and_data_source_id_go_together(modules_dir):
    with pytest.raises(SystemExit):
        pm.main(["--dry-run", "--kb-id", "KB1", "--modules-dir", str(modules_dir)])
