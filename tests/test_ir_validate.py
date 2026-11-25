"""Tests for semantic IR validation (src/ir/validate.py)."""

import copy
import json
from collections.abc import Callable

import pytest

from ir import EXAMPLES_DIR
from ir.validate import IRValidationError, check_ir, validate_ir


@pytest.fixture
def ir() -> dict:
    return json.loads((EXAMPLES_DIR / "three_tier_web.json").read_text(encoding="utf-8"))


def res(ir: dict, rid: str) -> dict:
    return next(r for r in ir["resources"] if r["id"] == rid)


def res_index(ir: dict, rid: str) -> int:
    return next(i for i, r in enumerate(ir["resources"]) if r["id"] == rid)


def codes(issues, severity=None) -> set[str]:
    return {i.code for i in issues if severity is None or i.severity == severity}


def reviewed(ir: dict) -> dict:
    """The example IR after a typical review: unknown icon removed, questions answered."""
    out = copy.deepcopy(ir)
    out["stage"] = "reviewed"
    out["review"] = {"reviewed_by": "engineer@example.com", "reviewed_at": "2026-11-25T10:00:00Z"}
    out["resources"] = [r for r in out["resources"] if r["id"] != "unknown_1"]
    for q in out["questions"]:
        q["answer"] = "Remove" if q["id"] == "q_unknown_1" else "Yes"
    return out


def add_security_group(ir: dict, **props) -> None:
    ir["resources"].append(
        {
            "id": "sg_test",
            "type": "security_group",
            "label": "test",
            "origin": "diagram",
            "confidence": 1.0,
            "parent": "vpc_main",
            "properties": props,
        }
    )


# --- happy paths -------------------------------------------------------------


def test_example_has_no_issues(ir):
    assert validate_ir(ir) == []


def test_reviewed_example_only_warns_about_removed_item(ir):
    issues = validate_ir(reviewed(ir))
    assert codes(issues, "error") == set()
    # q_unknown_1 still points at the removed icon: kept as history, flagged as a warning.
    assert [(i.code, i.path) for i in issues] == [
        ("unknown_reference", "/questions/0/related_ids/0")
    ]


def test_enriched_ir_may_contain_inferred_items(ir):
    out = reviewed(ir)
    out["stage"] = "enriched"
    add_security_group(
        out,
        attached_to=["asg_app"],
        ingress=[
            {
                "from_resource": "alb_web",
                "port": 8080,
                "protocol": "tcp",
                "derived_from_link": "l_alb_app",
            }
        ],
    )
    res(out, "sg_test").update(origin="inferred", rationale="From link l_alb_app")
    assert codes(validate_ir(out), "error") == set()


# --- schema layer ---------------------------------------------------------------


def test_schema_errors_are_reported_alone(ir):
    res(ir, "vpc_main")["properties"]["cidr"] = "10.0.0.0/33"
    res(ir, "asg_app")["parent"] = "does_not_exist"  # would be a semantic error, but not reached
    issues = validate_ir(ir)
    assert codes(issues) == {"schema"}
    assert issues[0].path == f"/resources/{res_index(ir, 'vpc_main')}/properties/cidr"


def test_invalid_timestamp_is_rejected(ir):
    ir["source"]["extracted_at"] = "yesterday"
    assert codes(validate_ir(ir)) == {"schema"}


# --- errors -----------------------------------------------------------------------


def _set(rid: str, **values) -> Callable[[dict], None]:
    return lambda ir: res(ir, rid).update(values)


def _props(rid: str, **values) -> Callable[[dict], None]:
    return lambda ir: res(ir, rid)["properties"].update(values)


ERROR_CASES: dict[str, tuple[Callable[[dict], None], str]] = {
    # identity and references
    "duplicate_id_across_collections": (_set("igw", id="az_a"), "duplicate_id"),
    "unknown_parent": (_set("asg_app", parent="subnet_missing"), "unknown_reference"),
    "unknown_link_target": (lambda ir: ir["links"][0].update(to="ghost"), "unknown_reference"),
    "link_to_a_group": (lambda ir: ir["links"][0].update(to="az_a"), "wrong_reference_type"),
    "resource_group_is_a_resource": (
        _set("subnet_app_a", groups=["vpc_main"]),
        "wrong_reference_type",
    ),
    "unknown_question_target": (
        lambda ir: ir["questions"][1]["related_ids"].append("ghost"),
        "unknown_reference",
    ),
    "self_link": (lambda ir: ir["links"][0].update(to=ir["links"][0]["from"]), "self_link"),
    "sg_attached_to_unknown": (
        lambda ir: add_security_group(ir, attached_to=["ghost"]),
        "unknown_reference",
    ),
    "sg_rule_from_unknown_link": (
        lambda ir: add_security_group(
            ir,
            ingress=[
                {
                    "from_resource": "alb_web",
                    "port": 80,
                    "protocol": "tcp",
                    "derived_from_link": "ghost",
                }
            ],
        ),
        "unknown_reference",
    ),
    # containment
    "group_parent_cycle": (
        lambda ir: (ir["groups"][1].update(parent="az_b"), ir["groups"][2].update(parent="az_a")),
        "parent_cycle",
    ),
    "resource_is_own_parent": (_set("asg_app", parent="asg_app"), "parent_cycle"),
    "subnet_outside_any_vpc": (_set("subnet_app_a", parent="az_a"), "invalid_parent"),
    "nat_directly_in_vpc": (_set("nat_a", parent="vpc_main"), "invalid_parent"),
    "app_inside_database": (_set("asg_app", parent="rds_main"), "invalid_parent"),
    # network
    "cidr_host_bits_set": (_props("vpc_main", cidr="10.0.0.1/16"), "cidr_not_network"),
    "vpc_cidr_too_large": (_props("vpc_main", cidr="10.0.0.0/8"), "cidr_size"),
    "subnet_cidr_too_small": (_props("subnet_app_a", cidr="10.0.10.0/29"), "cidr_size"),
    "subnet_outside_vpc_range": (_props("subnet_app_a", cidr="10.1.0.0/24"), "subnet_outside_vpc"),
    "subnets_overlap": (_props("subnet_app_a", cidr="10.0.0.0/25"), "subnet_overlap"),
    "az_in_other_region": (
        _props("subnet_app_a", availability_zone="us-west-2a"),
        "az_region_mismatch",
    ),
    # settings
    "asg_min_above_max": (_props("asg_app", min_size=5), "asg_capacity"),
    "asg_desired_above_max": (_props("asg_app", desired_capacity=10), "asg_capacity"),
    # stage rules
    "inferred_item_before_enrichment": (
        _set("igw", origin="inferred", rationale="x"),
        "origin_not_allowed_at_stage",
    ),
    "engineer_item_at_extraction": (_set("igw", origin="engineer"), "origin_not_allowed_at_stage"),
    "unknown_without_blocking_question": (
        lambda ir: ir["questions"][0].update(severity="advisory"),
        "unknown_without_question",
    ),
}


@pytest.mark.parametrize(("mutate", "expected"), ERROR_CASES.values(), ids=ERROR_CASES.keys())
def test_error_cases(ir, mutate, expected):
    mutate(ir)
    assert expected in codes(validate_ir(ir), "error")


def test_overlap_is_reported_on_the_later_subnet(ir):
    res(ir, "subnet_app_a")["properties"]["cidr"] = "10.0.0.0/25"
    issue = next(i for i in validate_ir(ir) if i.code == "subnet_overlap")
    assert issue.path == f"/resources/{res_index(ir, 'subnet_app_a')}/properties/cidr"
    assert "subnet_public_a" in issue.message


def test_cycle_is_reported_once(ir):
    ir["groups"][1]["parent"] = "az_b"
    ir["groups"][2]["parent"] = "az_a"
    assert [i.code for i in validate_ir(ir)].count("parent_cycle") == 1


def test_host_bits_message_suggests_fix(ir):
    res(ir, "vpc_main")["properties"]["cidr"] = "10.0.0.1/16"
    issue = next(i for i in validate_ir(ir) if i.code == "cidr_not_network")
    assert "10.0.0.0/16" in issue.message


# --- stage rules after review ---------------------------------------------------------


def test_reviewed_ir_requires_blocking_answers(ir):
    out = reviewed(ir)
    out["questions"][0]["answer"] = "   "
    assert "unanswered_blocking_question" in codes(validate_ir(out), "error")


def test_reviewed_ir_cannot_keep_unknown_items(ir):
    out = reviewed(ir)
    out["resources"].append(copy.deepcopy(res(ir, "unknown_1")))
    assert "unresolved_unknown" in codes(validate_ir(out), "error")


def test_missing_parent_is_warning_at_extraction_and_error_after_review(ir):
    res(ir, "subnet_app_a").pop("parent")
    assert "missing_parent" in codes(validate_ir(ir), "warning")

    out = reviewed(ir)
    assert "missing_parent" in codes(validate_ir(out), "error")


def test_unanswered_question_targets_stay_errors_after_review(ir):
    out = reviewed(ir)
    out["questions"][1]["answer"] = None
    out["questions"][1]["severity"] = "advisory"
    out["questions"][1]["related_ids"].append("ghost")
    assert "unknown_reference" in codes(validate_ir(out), "error")


# --- warnings ------------------------------------------------------------------------------

WARNING_CASES: dict[str, tuple[Callable[[dict], None], str]] = {
    "s3_drawn_inside_vpc": (_set("s3_assets", parent="vpc_main"), "regional_resource_in_network"),
    "nat_in_private_subnet": (_set("nat_a", parent="subnet_app_a"), "nat_not_public"),
    "database_in_public_subnet": (
        _set("rds_main", parent="subnet_public_a"),
        "rds_in_public_subnet",
    ),
}


@pytest.mark.parametrize(("mutate", "expected"), WARNING_CASES.values(), ids=WARNING_CASES.keys())
def test_warning_cases(ir, mutate, expected):
    mutate(ir)
    issues = validate_ir(ir)
    assert codes(issues, "error") == set()
    assert expected in codes(issues, "warning")


# --- check_ir ------------------------------------------------------------------------------


def test_check_ir_returns_warnings_when_valid(ir):
    res(ir, "s3_assets")["parent"] = "vpc_main"
    warnings = check_ir(ir)
    assert [w.code for w in warnings] == ["regional_resource_in_network"]


def test_check_ir_raises_with_all_issues(ir):
    res(ir, "asg_app")["parent"] = "ghost"
    res(ir, "subnet_app_a")["properties"]["cidr"] = "10.1.0.0/24"
    with pytest.raises(IRValidationError) as excinfo:
        check_ir(ir)
    assert {"unknown_reference", "subnet_outside_vpc"} <= codes(excinfo.value.issues)
    assert str(excinfo.value).startswith("2 IR error(s):")
