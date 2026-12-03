"""One agent turn, driven through the `ModelRuntime` port. See spec §7.

The agent never touches a model client: the runtime (Agent SDK or Anthropic
API, chosen in `composition.build_model_runtime`) runs the turn and calls the
catalog's tool handlers, so the gated tools keep their `ConfirmationChannel`
(invariants 1 and 2). This seam stays so every surface calls the model the same
way, and tests can spy on one name per surface.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable
from agentic_cab.tools.catalog import ToolHandler

__all__ = ["ToolHandler", "run_turn"]


async def run_turn(
    runtime: ModelRuntime,
    *,
    user_message: str,
    history: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    handlers: Mapping[str, ToolCallable],
    meter: CostMeter,
    clock: Clock,
) -> tuple[str, list[dict[str, Any]]]:
    """Run one user turn until the model returns a final text response.

    Returns (final_assistant_text, new_history), exactly as the runtime returns them.
    """
    return await runtime.run_turn(
        user_message=user_message,
        history=history,
        tools=tools,
        handlers=handlers,
        meter=meter,
        clock=clock,
    )
