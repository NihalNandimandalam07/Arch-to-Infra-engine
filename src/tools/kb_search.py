"""`kb_search`: find approved modules by meaning in the module Knowledge Base (DESIGN.md §10).

The Requirements agent asks in plain English ("internal load balancer with HTTPS") and gets the
closest passages from the module READMEs, grouped by module. Results are advice only: the agent
must confirm a module, and read its exact inputs, with `registry_lookup`.

    kb_search("Postgres database with backups", kb_id=..., ir_type="rds_instance")

Searching with `ir_type` (the agent knows it from the IR) restricts results to modules that
declare that type, using the `ir_types` metadata publish_modules.py attaches to each document.
"""

from __future__ import annotations

import json
import re
from typing import Any

from tools.registry import Registry, ir_types

MAX_QUERY_CHARS = 1000  # our limit; long queries dilute the meaning being searched for
MAX_RESULTS = 10
EXCERPT_CHARS = 700
# The first line of every KB document is a generated HTML comment; it's noise in an excerpt.
_HEADER_COMMENT = re.compile(r"^<!--.*?-->\s*", re.S)


class SearchError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


KB_SEARCH_SPEC = {
    "name": "kb_search",
    "description": (
        "Search the approved module documentation by meaning. Returns the most relevant "
        "passages grouped by module, best first. Give `ir_type` when you know the IR resource "
        "type, to search only modules that build it. Results are advice: confirm the module and "
        "read its exact inputs with registry_lookup."
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
            "ir_type": {"type": "string", "description": "IR resource type, e.g. rds_instance"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "default": 5},
        },
    },
}


def _metadata_list(value: Any) -> list[str]:
    """Bedrock returns list metadata as strings that may carry JSON quotes ('"alb"')."""
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        if isinstance(item, str) and len(item) >= 2 and item[0] == item[-1] == '"':
            try:
                item = json.loads(item)
            except json.JSONDecodeError:
                item = item[1:-1]
        if item is not None:
            out.append(str(item))
    return out


def _metadata_str(value: Any) -> str:
    items = _metadata_list(value)
    return items[0] if items else ""


def _excerpt(text: str) -> str:
    text = _HEADER_COMMENT.sub("", text or "").strip()
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def search(
    query: str,
    *,
    kb_id: str,
    client: Any,
    ir_type: str | None = None,
    max_results: int = 5,
    registry: Registry | None = None,
) -> dict[str, Any]:
    """Search the Knowledge Base. Raises SearchError for a bad request.

    With `registry`, passages from modules (or versions) the registry doesn't currently offer
    are dropped and counted in `dropped`, so stale documents can never steer a choice.
    """
    query = (query or "").strip()
    if not query:
        raise SearchError("bad_request", "`query` is empty")
    if len(query) > MAX_QUERY_CHARS:
        raise SearchError("bad_request", f"`query` is longer than {MAX_QUERY_CHARS} characters")
    if not isinstance(max_results, int) or not 1 <= max_results <= MAX_RESULTS:
        raise SearchError("bad_request", f"`max_results` must be 1 to {MAX_RESULTS}")
    if ir_type is not None and ir_type not in ir_types():
        raise SearchError("unknown_ir_type", f"{ir_type!r} is not an IR resource type")

    vector_cfg: dict[str, Any] = {"numberOfResults": max_results}
    if ir_type:
        vector_cfg["filter"] = {"listContains": {"key": "ir_types", "value": ir_type}}
    response = client.retrieve(
        knowledgeBaseId=kb_id,
        retrievalQuery={"text": query},
        retrievalConfiguration={"vectorSearchConfiguration": vector_cfg},
    )

    passages, dropped = [], 0
    for r in response.get("retrievalResults", []):
        meta = r.get("metadata", {})
        module = _metadata_str(meta.get("module"))
        version = _metadata_str(meta.get("version"))
        if registry is not None:
            try:
                current = registry.get(module)
            except LookupError:
                dropped += 1  # unknown or withdrawn module
                continue
            if current.version != version:
                dropped += 1  # a document for an older version
                continue
        passages.append(
            {
                "module": module,
                "version": version,
                "ir_types": _metadata_list(meta.get("ir_types")),
                "score": round(float(r.get("score", 0.0)), 4),
                "excerpt": _excerpt(r.get("content", {}).get("text", "")),
            }
        )

    passages.sort(key=lambda p: -p["score"])
    ranked: dict[str, dict[str, Any]] = {}
    for p in passages:
        m = ranked.setdefault(
            p["module"],
            {
                "module": p["module"],
                "version": p["version"],
                "best_score": p["score"],
                "passages": [],
            },
        )
        m["passages"].append({"score": p["score"], "excerpt": p["excerpt"]})

    return {
        "query": query,
        "ir_type": ir_type,
        "modules": list(ranked.values()),  # best first
        "dropped": dropped,
        "note": "Advice only: confirm the module and read its exact inputs with registry_lookup.",
    }


def kb_search(
    query: str,
    *,
    kb_id: str,
    client: Any,
    ir_type: str | None = None,
    max_results: int = 5,
    registry: Registry | None = None,
) -> dict[str, Any]:
    """The `kb_search` tool: like `search`, but problems come back as {"error", "message"}."""
    try:
        return search(
            query,
            kb_id=kb_id,
            client=client,
            ir_type=ir_type,
            max_results=max_results,
            registry=registry,
        )
    except SearchError as e:
        return {"error": e.code, "message": str(e)}
