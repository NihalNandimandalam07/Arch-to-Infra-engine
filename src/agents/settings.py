"""Model settings for each agent (DESIGN.md D9, §8).

Every agent uses the same model (Claude Sonnet 5 on Bedrock, via bedrock-mantle) unless changed,
with its own effort level and output limit. Environment variables override the defaults, so
AgentCore (step 6) sets them in config rather than code:

    A2I_AGENT_MODEL_ID              model for every agent (default anthropic.claude-sonnet-5)
    A2I_AGENT_<NAME>_EFFORT         low | medium | high | xhigh | max, per agent
    A2I_AGENT_<NAME>_MAX_TOKENS     output limit per model call, per agent
    A2I_AGENT_MAX_TOOL_CALLS        tool calls allowed in one agent run (default 40)
    A2I_AGENT_TIMEOUT_SECONDS       per model request (default 600)
    AWS_REGION                      Bedrock region (default us-east-1)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace

DEFAULT_MODEL_ID = "anthropic.claude-sonnet-5"
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# name: (effort, max_tokens). Deep reasoning where the agent decides things; little where it
# mostly runs deterministic tools.
DEFAULTS: dict[str, tuple[str, int]] = {
    "orchestrator": ("low", 8_000),
    "architecture": ("medium", 16_000),
    "requirements": ("high", 32_000),
    "standards": ("medium", 16_000),
    "generation": ("low", 8_000),
}


class SettingsError(ValueError):
    """A setting has a value the agents can't use."""


@dataclass(frozen=True)
class AgentSettings:
    """How one agent calls the model."""

    agent: str
    model_id: str = DEFAULT_MODEL_ID
    effort: str = "medium"
    max_tokens: int = 16_000
    max_tool_calls: int = 40
    timeout_seconds: float = 600.0
    region: str = "us-east-1"

    def __post_init__(self) -> None:
        if self.effort not in EFFORTS:
            raise SettingsError(f"{self.agent}: effort {self.effort!r} is not one of {EFFORTS}")
        if not 1_000 <= self.max_tokens <= 128_000:
            raise SettingsError(f"{self.agent}: max_tokens must be 1000-128000")
        if not 1 <= self.max_tool_calls <= 500:
            raise SettingsError(f"{self.agent}: max_tool_calls must be 1-500")
        if self.timeout_seconds <= 0:
            raise SettingsError(f"{self.agent}: timeout_seconds must be positive")

    @classmethod
    def for_agent(cls, agent: str, env: Mapping[str, str] | None = None) -> AgentSettings:
        """The settings for a named agent: its defaults, then environment overrides."""
        if agent not in DEFAULTS:
            raise SettingsError(f"unknown agent {agent!r}; agents: {sorted(DEFAULTS)}")
        env = os.environ if env is None else env
        effort, max_tokens = DEFAULTS[agent]
        prefix = f"A2I_AGENT_{agent.upper()}_"
        return cls(
            agent=agent,
            model_id=env.get("A2I_AGENT_MODEL_ID") or DEFAULT_MODEL_ID,
            effort=env.get(prefix + "EFFORT") or effort,
            max_tokens=_int(env, prefix + "MAX_TOKENS", max_tokens),
            max_tool_calls=_int(env, "A2I_AGENT_MAX_TOOL_CALLS", 40),
            timeout_seconds=float(_int(env, "A2I_AGENT_TIMEOUT_SECONDS", 600)),
            region=env.get("AWS_REGION") or "us-east-1",
        )

    def with_changes(self, **changes: object) -> AgentSettings:
        return replace(self, **changes)  # type: ignore[arg-type]


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a whole number, got {raw!r}") from None
