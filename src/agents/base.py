"""Running one agent: a Strands Agent with a narrow tool set and a submit tool (DESIGN.md §8).

    run = run_agent(
        settings=AgentSettings.for_agent("architecture"),
        system_prompt="You analyse ...",
        prompt="Analyse this IR:\n" + data_block("reviewed_ir", ir),
        submit=SubmitTool("submit_analysis", "...", ANALYSIS_SCHEMA, check=...),
        tools=[...],
    )
    run.output        # the accepted answer (valid against the schema and the checks)

The run ends when the submit tool accepts an answer. If the model stops without submitting, it
is reminded once. A run with no accepted answer raises AgentError, which carries the AgentRun
(tokens, tool calls, the rejected answers' problems), so a failure can always be explained.

record_run() saves the AgentRun as runs/<agent>-<n>.json in the job's artifacts.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from strands import Agent
from strands.tools.executors import SequentialToolExecutor
from strands.types.exceptions import (
    ContextWindowOverflowException,
    MaxTokensReachedException,
)

from agents.artifacts import ArtifactError, ArtifactStore
from agents.model import build_model
from agents.settings import AgentSettings
from agents.tools import DATA_RULE, RUN_STATE, RunState, SubmitTool

REMINDER = "You stopped without calling {name}. Call {name} now with your complete answer."


@dataclass
class AgentRun:
    """What happened in one agent run."""

    agent: str
    model_id: str
    effort: str
    ok: bool = False
    output: Any = None
    stop_reason: str = ""
    error: str = ""
    seconds: float = 0.0
    model_calls: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    rejected_submissions: list[list[str]] = field(default_factory=list)
    repaired_parameters: list[str] = field(default_factory=list)  # see agents.tools
    reminded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AgentError(RuntimeError):
    """The agent gave no accepted answer. `run` says why."""

    def __init__(self, run: AgentRun):
        self.run = run
        super().__init__(f"{run.agent} agent failed: {run.error}")


def _usage(agent: Agent) -> tuple[int, dict[str, int]]:
    metrics = agent.event_loop_metrics
    raw = dict(metrics.accumulated_usage)
    usage = {
        "input_tokens": int(raw.get("inputTokens", 0)),
        "output_tokens": int(raw.get("outputTokens", 0)),
        "cache_read_tokens": int(raw.get("cacheReadInputTokens", 0)),
        "cache_write_tokens": int(raw.get("cacheWriteInputTokens", 0)),
        "total_tokens": int(raw.get("totalTokens", 0)),
    }
    return metrics.cycle_count, usage


def run_agent(
    *,
    settings: AgentSettings,
    system_prompt: str,
    prompt: str,
    submit: SubmitTool,
    tools: Sequence[Any] = (),
    model: Any = None,
    sequential: bool = False,
) -> AgentRun:
    """Run one agent until it submits an accepted answer. Raises AgentError otherwise.

    `model` is for tests (agents.testing.ScriptedModel); default is Claude on Bedrock.
    `sequential` runs the tools of one model turn one after another instead of together (the
    orchestrator: its tools are whole agents, which must never run at the same time).
    """
    state = RunState(max_tool_calls=settings.max_tool_calls)
    owned = model is None  # a client we create, we close
    model = model if model is not None else build_model(settings)
    agent = Agent(
        model=model,
        system_prompt=f"{system_prompt.strip()}\n\n{DATA_RULE}",
        tools=[*tools, submit.tool],
        callback_handler=None,  # no printing
        context_manager=False,  # no trimming or summarising: the IR never drops out
        name=settings.agent,
        tool_executor=SequentialToolExecutor() if sequential else None,
    )
    run = AgentRun(settings.agent, settings.model_id, settings.effort)
    start = time.monotonic()

    async def converse() -> None:
        # One event loop for the whole run, and the client is closed in it: an HTTP client
        # closed after its loop has ended prints "Event loop is closed" tracebacks.
        try:
            result = await agent.invoke_async(prompt, invocation_state={RUN_STATE: state})
            run.stop_reason = str(result.stop_reason)
            if (state.submitted is None and run.stop_reason == "end_turn"
                    and not state.limit_reached):  # fmt: skip
                run.reminded = True
                result = await agent.invoke_async(
                    REMINDER.format(name=submit.name), invocation_state={RUN_STATE: state}
                )
                run.stop_reason = str(result.stop_reason)
        finally:
            client = getattr(model, "client", None)
            if owned and client is not None:
                await client.close()

    try:
        asyncio.run(converse())
    except MaxTokensReachedException:
        run.error = f"the answer was longer than max_tokens ({settings.max_tokens})"
    except ContextWindowOverflowException:
        run.error = "the conversation outgrew the model's context window"
    except Exception as e:  # throttling, access denied, network: the run can't go on
        cause = getattr(e, "original_exception", None) or e  # Strands wraps it
        run.error = f"model call failed: {type(cause).__name__}: {cause}"
    finally:
        run.seconds = round(time.monotonic() - start, 1)
        run.model_calls, run.usage = _usage(agent)
        run.tool_calls = [asdict(c) for c in state.calls]
        run.rejected_submissions = state.rejected_submissions
        run.repaired_parameters = state.repaired_parameters

    if state.submitted is not None:
        run.ok, run.output, run.error, run.stop_reason = True, state.submitted, "", "submitted"
        return run
    if not run.error:
        if len(state.rejected_submissions) >= submit.max_rejections:
            run.error = f"{len(state.rejected_submissions)} answers were rejected"
        elif state.limit_reached:
            run.error = f"the tool call limit ({settings.max_tool_calls}) was reached"
        else:
            run.error = f"no answer was submitted (stop reason {run.stop_reason})"
    raise AgentError(run)


def record_run(store: ArtifactStore, run: AgentRun) -> str:
    """Save the run as runs/<agent>-<n>.json (the next free n); returns the key."""
    for n in range(1, 1000):
        key = f"runs/{run.agent}-{n}.json"
        if not store.exists(key):
            store.write_json(key, run.to_dict())
            return key
    raise ArtifactError(f"too many runs of {run.agent}")
