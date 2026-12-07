"""The `ModelRuntime` port and the agent seam that delegates to it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Self

from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable


class _RecordingRuntime:
    """Records the keywords of each call and returns a fixed tuple."""

    def __init__(self: Self, result: tuple[str, list[dict[str, Any]]]) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def run_turn(
        self: Self,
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
        return self.result


def test_fake_runtime_satisfies_the_port() -> None:
    assert isinstance(_RecordingRuntime(("", [])), ModelRuntime)  # noqa: S101 pytest assertion


def test_an_object_without_run_turn_is_not_a_runtime() -> None:
    assert not isinstance(object(), ModelRuntime)  # noqa: S101 pytest assertion
