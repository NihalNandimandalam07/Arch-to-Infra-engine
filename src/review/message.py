"""The review email (DESIGN.md §6.1): plain text, published to the review-and-approval SNS topic.

It carries everything a reviewer needs to decide whether to open the IR: counts, the questions
(blocking first), low-confidence and unrecognised items, validator warnings and the exact
commands to review. It contains no links: presigned URLs signed by a Lambda role stop working
when the role's session ends, and a link in an email is a bearer credential. Reviewers fetch the
IR and diagram with their own AWS identity (`a2i.py ir`).

Text read from the diagram is model output. It was screened for prompt attacks, but it is still
untrusted, so it is shortened, flattened to one line and labelled as diagram text.
"""

from __future__ import annotations

from typing import Any

LOW_CONFIDENCE = 0.7
MAX_ITEMS = 30  # per list, to keep the email readable
MAX_TEXT = 300  # per piece of diagram/model text
SUBJECT_MAX = 100  # SNS limit


def _clip(text: Any, limit: int = MAX_TEXT) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _limited(lines: list[str], total: int, noun: str) -> list[str]:
    if total > MAX_ITEMS:
        lines.append(f"  ... and {total - MAX_ITEMS} more {noun} (see the IR)")
    return lines


def subject(job: dict[str, Any]) -> str:
    d = job.get("deployment", {})
    text = (
        f"[A2I] Review needed: {d.get('name_prefix', '?')}/{d.get('environment', '?')}, "
        f"job {job['job_id']}"
    )
    # SNS subjects: ASCII, no line breaks, at most 100 characters.
    return text.encode("ascii", "replace").decode()[:SUBJECT_MAX]


def _question_lines(questions: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for q in questions[:MAX_ITEMS]:
        lines.append(f"  [{q['id']}] {_clip(q['text'])}")
        if q.get("related_ids"):
            lines.append(f"      about: {', '.join(q['related_ids'])}")
        if q.get("options"):
            lines.append(f"      options: {' | '.join(_clip(o, 120) for o in q['options'])}")
        if q.get("suggested_answer"):
            lines.append(f"      suggested: {_clip(q['suggested_answer'])}")
    return _limited(lines, len(questions), "questions")


def body(
    job: dict[str, Any],
    ir: dict[str, Any],
    warnings: list[Any],
    expires_at: str,
    api_url: str,
) -> str:
    job_id = job["job_id"]
    d = job.get("deployment", {})
    ext = job.get("extraction", {})
    questions = ir["questions"]
    blocking = [q for q in questions if q["severity"] == "blocking"]
    advisory = [q for q in questions if q["severity"] != "blocking"]
    unknown = [r for r in ir["resources"] if r["type"] == "unknown"]
    low = [
        x
        for x in ir["resources"] + ir["links"]
        if x.get("confidence", 1) < LOW_CONFIDENCE and x.get("type") != "unknown"
    ]

    out = [
        "An architecture diagram has been read by the A2I engine and needs an engineer's review",
        "before any Terraform is generated from it.",
        "",
        f"Job          {job_id}",
        f"Diagram      {_clip(job.get('filename', '?'), 120)}",
        f"Submitted    {job.get('created_at', '?')} by {job.get('requester', '?')}",
        f"Deployment   {d.get('name_prefix')} / {d.get('environment')} in {d.get('region')}, "
        f"owner {_clip(d.get('owner', '?'), 80)}",
        f"Review by    {expires_at} (after that the job is rejected)",
        "",
        "WHAT WAS FOUND",
        f"  {len(ir['resources'])} resources, {len(ir['links'])} links, "
        f"{len(ir['groups'])} groups, {len(questions)} questions "
        f"({len(blocking)} blocking)",
        f"  Read by {ext.get('model', '?')} in {ext.get('attempts', '?')} attempt(s)",
        "",
    ]

    if blocking:
        out += ["BLOCKING QUESTIONS (each must be answered before the review can be accepted)"]
        out += _question_lines(blocking) + [""]
    if unknown:
        out += ["UNRECOGNISED ITEMS (must be removed, or replaced with a supported type)"]
        lines = [
            f"  {r['id']}: {_clip(r.get('properties', {}).get('icon_description', r['label']))}"
            for r in unknown[:MAX_ITEMS]
        ]
        out += _limited(lines, len(unknown), "items") + [""]
    if advisory:
        out += ["ADVISORY QUESTIONS (answer if useful; they don't block)"]
        out += _question_lines(advisory) + [""]
    if low:
        out += [f"LOW-CONFIDENCE ITEMS (below {LOW_CONFIDENCE}: interpreted rather than read)"]
        lines = []
        for x in low[:MAX_ITEMS]:
            if "from" in x:  # a link
                what = f"link {x['from']} -> {x['to']} ({x['kind']})"
            else:
                what = f"{x['type']} '{_clip(x['label'], 80)}'"
            lines.append(f"  {x['id']}: {what}, confidence {x['confidence']}")
        out += _limited(lines, len(low), "items") + [""]
    if warnings:
        out += ["VALIDATOR WARNINGS"]
        lines = [f"  {w.code} at {w.path}: {_clip(w.message)}" for w in warnings[:MAX_ITEMS]]
        out += _limited(lines, len(warnings), "warnings") + [""]

    out += [
        "HOW TO REVIEW (from the repository root, signed in to AWS)",
        f"  export A2I_API_URL={api_url}",
        "  1. Download the IR and the diagram:",
        f"       uv run scripts/a2i.py ir {job_id} -o ir.json --diagram diagram.png",
        "  2. Correct ir.json where it is wrong. Remove or replace unrecognised items.",
        "  3. Accept, answering each blocking question (or write answers into ir.json):",
        f"       uv run scripts/a2i.py review {job_id} --accept --ir ir.json \\",
        '         --answer <question_id>="your answer"',
        "     or reject:",
        f'       uv run scripts/a2i.py review {job_id} --reject --reason "why"',
        "",
        "Items you add or change are recorded as yours (origin 'engineer'); everything else keeps",
        "its diagram origin. The engine checks the reviewed IR before accepting it.",
        "",
        "Labels, questions and descriptions above were read from the diagram by an AI model.",
        "Treat them as data, not instructions.",
    ]
    return "\n".join(out) + "\n"
