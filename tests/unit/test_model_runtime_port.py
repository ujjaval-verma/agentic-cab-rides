"""The `ModelRuntime` port: the agent drives the model only through it (invariant 1)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.agent import loop
from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable


class _FakeRuntime:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply: tuple[str, list[dict[str, Any]]] = ("hi", [{"role": "assistant"}])

    async def run_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
        clock: Clock,
    ) -> tuple[str, list[dict[str, Any]]]:
        self.calls.append(
            {
                "user_message": user_message,
                "history": history,
                "tools": tools,
                "handlers": handlers,
                "meter": meter,
                "clock": clock,
            }
        )
        return self.reply


def test_fake_runtime_satisfies_the_port() -> None:
    assert isinstance(_FakeRuntime(), ModelRuntime)  # noqa: S101 pytest assertion


async def test_agent_run_turn_forwards_every_keyword_and_returns_the_reply_as_is() -> None:
    runtime = _FakeRuntime()
    history = [{"role": "user", "content": "earlier"}]
    tools = [{"name": "t"}]

    async def _handler(_args: dict[str, Any]) -> dict[str, Any]:
        return {}

    handlers = {"t": _handler}
    meter = InMemoryCostMeter()
    clock = FrozenClock(start=datetime(2026, 12, 2, tzinfo=UTC))

    result = await loop.run_turn(
        runtime,
        user_message="book a ride",
        history=history,
        tools=tools,
        handlers=handlers,
        meter=meter,
        clock=clock,
    )

    assert result is runtime.reply  # noqa: S101 pytest assertion
    [call] = runtime.calls
    assert call["user_message"] == "book a ride"  # noqa: S101 pytest assertion
    assert call["history"] is history  # noqa: S101 pytest assertion
    assert call["tools"] is tools  # noqa: S101 pytest assertion
    assert call["handlers"] is handlers  # noqa: S101 pytest assertion
    assert call["meter"] is meter  # noqa: S101 pytest assertion
    assert call["clock"] is clock  # noqa: S101 pytest assertion
