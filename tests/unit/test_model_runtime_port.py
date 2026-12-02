"""The `ModelRuntime` port: the agent drives the model only through it (invariant 1)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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
