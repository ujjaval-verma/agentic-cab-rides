"""One agent turn, driven through the `ModelRuntime` port.

The agent never talks to a model SDK: which "brain" runs the turn (the Claude
Agent SDK on the user's Claude Code login, or the Anthropic API) is an adapter
chosen in `agentic_cab.composition`. This delegate keeps one call site for every
surface (REPL, web, scenarios), so a test can spy on `run_turn` per surface.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable

ToolHandler = ToolCallable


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
    """Run one user turn on `runtime`; returns (final_assistant_text, new_history).

    A raising tool handler ends the turn with that exception and no history
    (the port's tool-exception contract, `core/ports.py::ModelRuntime`).
    """
    return await runtime.run_turn(
        user_message=user_message,
        history=history,
        tools=tools,
        handlers=handlers,
        meter=meter,
        clock=clock,
    )
