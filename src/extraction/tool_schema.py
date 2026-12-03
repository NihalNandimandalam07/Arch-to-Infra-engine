"""The `record_architecture` tool schema, derived from the IR schema (src/ir/schema.json).

The model fills in only what it can see on the diagram: groups, resources, links and questions.
The handler adds ir_version, job_id, stage, source and deployment itself, so the model cannot
change them. Compared with the IR schema:

- `origin` is fixed to "diagram" (extraction never infers resources);
- questions have no `answer`/`answered_by` (those belong to the reviewer);
- `rationale` is left out of resources (it is required only for inferred items).

Why not `strict: true`: a strict tool guarantees schema-valid arguments, but Bedrock compiles it
into a grammar and rejects this schema as too large ("The compiled grammar is too large"), even
when flattened. The tool is therefore sent as a normal tool with the full schema, and the
handler validates the assembled IR against the IR schema and semantic rules
(src/ir/validate.py), sending any errors back to the model for one correction round.
"""

from __future__ import annotations

import copy
from functools import cache
from typing import Any

from ir import load_schema

TOOL_NAME = "record_architecture"

TOOL_DESCRIPTION = (
    "Record the architecture read from the diagram: groups (regions, availability zones, tiers "
    "and other boxes that are not infrastructure), resources, links between resources, and "
    "questions about anything ambiguous. Call this exactly once with the complete result."
)


@cache
def tool_input_schema() -> dict[str, Any]:
    ir = load_schema()
    defs = copy.deepcopy(ir["$defs"])
    for name in ("source", "deployment", "review"):
        defs.pop(name)

    defs["resource"]["properties"]["origin"] = {"const": "diagram"}
    defs["resource"]["properties"].pop("rationale")
    defs["resource"]["allOf"] = [
        rule
        for rule in defs["resource"]["allOf"]
        if rule.get("if", {}).get("properties", {}).get("origin") is None  # inferred-only rule
    ]
    defs["link"]["properties"]["origin"] = {"const": "diagram"}
    for field in ("answer", "answered_by"):
        defs["question"]["properties"].pop(field)

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["groups", "resources", "links", "questions"],
        "properties": {
            "groups": {"type": "array", "items": {"$ref": "#/$defs/group"}},
            "resources": {"type": "array", "items": {"$ref": "#/$defs/resource"}},
            "links": {"type": "array", "items": {"$ref": "#/$defs/link"}},
            "questions": {"type": "array", "items": {"$ref": "#/$defs/question"}},
        },
        "$defs": defs,
    }


def tool_definition() -> dict[str, Any]:
    return {
        "name": TOOL_NAME,
        "description": TOOL_DESCRIPTION,
        "input_schema": tool_input_schema(),
    }
