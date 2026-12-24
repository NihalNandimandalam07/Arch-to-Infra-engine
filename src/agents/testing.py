"""A stand-in for Claude, for tests and dry runs: no AWS, no cost, the same every time.

    model = ScriptedModel([
        [use("registry_lookup", {"ir_type": "rds_instance"})],     # 1st model call
        [text("Done."), use("submit_analysis", {...})],             # 2nd model call
    ])
    run = run_agent(..., model=model)
    model.requests[1]["tool_results"]   # what the tools answered before the 2nd call

Each reply is a list of blocks: text(...), use(name, input), or an Exception to raise (e.g. to
test throttling). A reply can also be a function of the conversation so far that returns the
blocks, for answers that depend on a tool result. Replies end with stop reason "tool_use" if
they use a tool, else "end_turn"; pass stop="max_tokens" to text() to imitate a cut-off answer.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from strands.models.model import Model


@dataclass(frozen=True)
class _Text:
    text: str
    stop: str | None = None


@dataclass(frozen=True)
class _Use:
    name: str
    input: dict[str, Any]
    id: str | None = None


def text(value: str, *, stop: str | None = None) -> _Text:
    return _Text(value, stop)


def use(name: str, tool_input: dict[str, Any], *, id: str | None = None) -> _Use:  # noqa: A002
    return _Use(name, tool_input, id)


Reply = list[Any] | Callable[[list[dict[str, Any]]], list[Any]]


def tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tool results in the last user message: [{"status", "content" (parsed JSON or text)}]."""
    if not messages or messages[-1].get("role") != "user":
        return []
    out = []
    for block in messages[-1].get("content", []):
        result = block.get("toolResult")
        if result is None:
            continue
        raw = "".join(c.get("text", "") for c in result.get("content", []))
        try:
            content: Any = json.loads(raw)
        except json.JSONDecodeError:
            content = raw
        out.append({"status": result.get("status"), "content": content})
    return out


class ScriptedModel(Model):
    """Replays scripted replies and records every request it gets."""

    def __init__(self, replies: list[Reply], *, input_tokens: int = 1000, output_tokens: int = 100):
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.config: dict[str, Any] = {"model_id": "scripted"}
        self._usage = (input_tokens, output_tokens)
        self._ids = 0

    def update_config(self, **model_config: Any) -> None:
        self.config.update(model_config)

    def get_config(self) -> dict[str, Any]:
        return self.config

    async def structured_output(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        raise NotImplementedError("the agents use a submit tool, not structured output")
        yield  # pragma: no cover

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.requests.append({
            "messages": copy.deepcopy(messages),
            "tool_names": [t["name"] for t in tool_specs or []],
            "system_prompt": system_prompt,
            "tool_results": tool_results(messages),
        })  # fmt: skip
        if not self.replies:
            raise AssertionError(
                f"ScriptedModel has no reply left for request {len(self.requests)}"
            )
        reply = self.replies.pop(0)
        blocks = reply(messages) if callable(reply) else reply

        yield {"messageStart": {"role": "assistant"}}
        stop = "end_turn"
        for block in blocks:
            if isinstance(block, BaseException):
                raise block
            if isinstance(block, _Text):
                yield {"contentBlockStart": {"start": {}}}
                yield {"contentBlockDelta": {"delta": {"text": block.text}}}
                yield {"contentBlockStop": {}}
                stop = block.stop or stop
            else:
                self._ids += 1
                tool_id = block.id or f"tool-{self._ids}"
                start = {"toolUse": {"toolUseId": tool_id, "name": block.name}}
                yield {"contentBlockStart": {"start": start}}
                delta = {"toolUse": {"input": json.dumps(block.input)}}
                yield {"contentBlockDelta": {"delta": delta}}
                yield {"contentBlockStop": {}}
                stop = "tool_use"
        yield {"messageStop": {"stopReason": stop}}
        inp, out = self._usage
        yield {"metadata": {"usage": {"inputTokens": inp, "outputTokens": out,
                                      "totalTokens": inp + out},
                            "metrics": {"latencyMs": 1}}}  # fmt: skip
