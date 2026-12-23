"""The six generation tools (DESIGN.md §9): enriched IR -> approved-module calls.

    from tools.generation import GenerationContext, run_tool
    result = run_tool("network", ir, registry=registry, context=GenerationContext("123456789012"))

Each tool returns {"tool", "ok", "calls", "decisions", "problems"}. `ok` is false when a problem
is blocking. Every call has already been checked against its module's module.json. The tools
are deterministic: the same IR, context and registry always give the same calls.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tools.registry import Registry

from .common import (
    GenerationContext,
    GenerationError,
    GenerationResult,
    IRView,
    ModuleCall,
    Ref,
    Var,
)
from .compute import generate_compute
from .database import generate_database
from .network import generate_network
from .observability import generate_observability
from .security import generate_security
from .storage import generate_storage

TOOLS: dict[str, Callable[[IRView], GenerationResult]] = {
    "network": generate_network,
    "compute": generate_compute,
    "storage": generate_storage,
    "database": generate_database,
    "security": generate_security,
    "observability": generate_observability,
}

_COVERS = {
    "network": "vpc, subnet, internet_gateway, nat_gateway (network-vpc) and alb (network-alb)",
    "compute": "ec2_instance (compute-ec2) and autoscaling_group (compute-asg)",
    "storage": "s3_bucket (storage-s3)",
    "database": "rds_instance (data-rds)",
    "security": "security_group with rules from links (security-sg), iam_role "
    "(security-iam-role) and kms_key (security-kms)",
    "observability": "cloudwatch_log_group and cloudwatch_alarm (obs-cloudwatch)",
}

# Tool definitions for the Terraform Generation agent. The IR is not passed by the model: the
# runtime gives each tool the job's enriched IR, so the model can't alter it on the way.
GENERATION_TOOL_SPECS = [
    {
        "name": f"generate_{name}",
        "description": (
            f"Turn the job's enriched IR into approved-module calls for {covers}. Returns the "
            "calls (each already validated against its module.json), the decisions made where "
            "the IR was silent, and problems; ok=false means a blocking problem must be fixed "
            "in the IR first. Deterministic: calling it again gives the same answer."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    for name, covers in _COVERS.items()
]


def run_tool(
    name: str, ir: dict[str, Any], *, registry: Registry, context: GenerationContext
) -> dict[str, Any]:
    """Run one tool. Raises GenerationError if the IR can't be generated from at all."""
    if name not in TOOLS:
        raise GenerationError(f"unknown generation tool {name!r}; tools: {sorted(TOOLS)}")
    return TOOLS[name](IRView(ir, context, registry)).to_dict()


def run_all(
    ir: dict[str, Any], *, registry: Registry, context: GenerationContext
) -> dict[str, dict[str, Any]]:
    """Run every tool on the same IR (what Assembly will start from)."""
    view = IRView(ir, context, registry)
    return {name: tool(view).to_dict() for name, tool in TOOLS.items()}


__all__ = [
    "GENERATION_TOOL_SPECS",
    "TOOLS",
    "GenerationContext",
    "GenerationError",
    "GenerationResult",
    "ModuleCall",
    "Ref",
    "Var",
    "run_all",
    "run_tool",
]
