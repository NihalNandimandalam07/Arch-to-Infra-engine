"""Turning a reviewer's submission into the reviewed IR (DESIGN.md §5, POST /jobs/{id}/review).

The reviewer sends back an edited copy of the extracted IR plus answers. The server, not the
reviewer, decides what the reviewed IR records about authorship:

- `ir_version`, `job_id`, `source` and `deployment` cannot change (the diagram and the request
  are fixed; a different deployment is a new job);
- `stage` becomes "reviewed" and `review` is filled in from the caller's identity;
- a resource, link or group that is new or differs from the extraction (ignoring origin and
  confidence) becomes origin "engineer" with confidence 1.0; one that is unchanged keeps the
  extraction's origin and confidence, so a reviewer can't relabel model output as their own;
- questions from the extraction can't be removed: blocking ones must be answered instead.
  Answers given separately (`answers`) are written into the questions, and every answered
  question records who answered it.

The result is then checked with the same validator as everything else (stage "reviewed": no
unknown items, blocking questions answered, parents present).
"""

from __future__ import annotations

import copy
from typing import Any

FIXED_FIELDS = ("ir_version", "job_id", "source", "deployment")
TRACKED = ("groups", "resources", "links")
IGNORED_IN_DIFF = ("origin", "confidence")


def _without(item: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in keys}


def _by_id(items: list[Any]) -> dict[str, dict[str, Any]]:
    return {i["id"]: i for i in items if isinstance(i, dict) and "id" in i}


def prepare_reviewed_ir(
    extracted: dict[str, Any],
    submitted: dict[str, Any],
    answers: dict[str, str],
    reviewer: str,
    reviewed_at: str,
    notes: str | None,
) -> tuple[dict[str, Any], dict[str, list[str]], list[dict[str, str]]]:
    """Return (reviewed IR, changes, problems). Problems are reported as 400s, before validation."""
    problems: list[dict[str, str]] = []
    reviewed = copy.deepcopy(submitted)

    for field in FIXED_FIELDS:
        if field in reviewed and reviewed[field] != extracted[field]:
            problems.append(
                {"path": f"/{field}", "message": f"{field} comes from the job and can't change"}
            )
        reviewed[field] = copy.deepcopy(extracted[field])
    reviewed["stage"] = "reviewed"

    # Authorship of groups, resources and links.
    changes: dict[str, list[str]] = {"added": [], "removed": [], "changed": []}
    for collection in TRACKED:
        before = _by_id(extracted[collection])
        items = reviewed.get(collection)
        if not isinstance(items, list):
            continue  # the validator reports the missing/invalid collection
        seen = set()
        for item in items:
            if not isinstance(item, dict) or "id" not in item:
                continue
            seen.add(item["id"])
            original = before.get(item["id"])
            if original is None:
                changes["added"].append(item["id"])
                changed = True
            else:
                changed = _without(item, IGNORED_IN_DIFF) != _without(original, IGNORED_IN_DIFF)
                if changed:
                    changes["changed"].append(item["id"])
            if collection == "groups":
                continue  # groups carry no origin/confidence
            if changed:
                item["origin"], item["confidence"] = "engineer", 1.0
            else:
                item["origin"], item["confidence"] = original["origin"], original["confidence"]
        changes["removed"] += [i for i in before if i not in seen]

    # Questions: none of the extraction's may be removed; merge answers; record who answered.
    questions = reviewed.get("questions")
    if isinstance(questions, list):
        by_id = _by_id(questions)
        for qid, original in _by_id(extracted["questions"]).items():
            if qid not in by_id:
                problems.append(
                    {
                        "path": "/questions",
                        "message": f"question '{qid}' was removed; answer it instead",
                    }
                )
            elif by_id[qid].get("severity") != original["severity"]:
                problems.append(
                    {
                        "path": f"/questions/{qid}",
                        "message": f"question '{qid}' must keep severity '{original['severity']}'",
                    }
                )
        for qid, text in answers.items():
            if qid not in by_id:
                problems.append(
                    {"path": f"/answers/{qid}", "message": f"no question with id '{qid}'"}
                )
                continue
            by_id[qid]["answer"] = text
        for question in by_id.values():
            if (question.get("answer") or "").strip():
                question["answered_by"] = reviewer
            else:
                question.pop("answered_by", None)

    summary = (
        "; ".join(f"{kind}: {', '.join(ids)}" for kind, ids in changes.items() if ids)
        or "no changes to groups, resources or links"
    )
    reviewed["review"] = {"reviewed_by": reviewer, "reviewed_at": reviewed_at}
    reviewed["review"]["changes_summary"] = summary[:4000]
    if notes:
        reviewed["review"]["notes"] = notes
    return reviewed, changes, problems
