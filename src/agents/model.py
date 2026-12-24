"""The Strands model every agent uses: Claude through the Anthropic SDK on Bedrock (DESIGN.md D9).

Strands' AnthropicModel accepts a ready-made client, so the agents call Claude exactly the way
extraction does: AsyncAnthropicBedrockMantle (the Messages API on bedrock-mantle), with adaptive
thinking and an explicit effort level. Like extraction, nothing forces tool_choice or prefills
the reply, so the code keeps working on newer models.

Prompt caching is on: the system prompt and tool definitions are cached, so each turn of a long
agent run re-reads them cheaply.
"""

from __future__ import annotations

from typing import Any

from strands.models import CacheConfig
from strands.models.anthropic import AnthropicModel

from agents.settings import AgentSettings


def bedrock_client(settings: AgentSettings) -> Any:
    """The async Anthropic client for Bedrock (bedrock-mantle), with the usual AWS credentials."""
    from anthropic import AsyncAnthropicBedrockMantle

    return AsyncAnthropicBedrockMantle(
        aws_region=settings.region, timeout=settings.timeout_seconds, max_retries=2
    )


def build_model(settings: AgentSettings, *, client: Any = None) -> AnthropicModel:
    """A Strands model for one agent. `client` is for tests; default is the Bedrock client."""
    return AnthropicModel(
        client=client if client is not None else bedrock_client(settings),
        model_id=settings.model_id,
        max_tokens=settings.max_tokens,
        params={
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": settings.effort},
        },
        cache_config=CacheConfig(strategy="anthropic", system_prompt_ttl=True, tools_ttl=True),
    )
