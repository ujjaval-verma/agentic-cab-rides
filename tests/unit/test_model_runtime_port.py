"""The `ModelRuntime` port and the agent seam that delegates to it."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Self

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.agent.loop import run_turn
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

    def close(self: Self) -> None:
        return None


class _NoCloseRuntime:
    """Has `run_turn` but no `close`: cannot release its session state."""

    async def run_turn(self: Self, **_kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        return "", []


def test_fake_runtime_satisfies_the_port() -> None:
    assert isinstance(_RecordingRuntime(("", [])), ModelRuntime)  # noqa: S101 pytest assertion


def test_an_object_without_run_turn_is_not_a_runtime() -> None:
    assert not isinstance(object(), ModelRuntime)  # noqa: S101 pytest assertion


def test_an_object_without_close_is_not_a_runtime() -> None:
    assert not isinstance(_NoCloseRuntime(), ModelRuntime)  # noqa: S101 pytest assertion


async def test_run_turn_forwards_every_keyword_and_returns_the_runtime_tuple() -> None:
    result: tuple[str, list[dict[str, Any]]] = ("hi", [{"role": "user", "content": "x"}])
    runtime = _RecordingRuntime(result)

    async def _handler(_args: dict[str, Any]) -> dict[str, Any]:
        return {}

    history: list[dict[str, Any]] = [{"role": "user", "content": "before"}]
    tools: list[dict[str, Any]] = [{"name": "t"}]
    handlers = {"t": _handler}
    meter = InMemoryCostMeter()
    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))

    got = await run_turn(
        runtime,
        user_message="hello",
        history=history,
        tools=tools,
        handlers=handlers,
        meter=meter,
        clock=clock,
    )

    assert got is result  # noqa: S101 pytest assertion
    assert runtime.calls == [  # noqa: S101 pytest assertion
        {
            "user_message": "hello",
            "history": history,
            "tools": tools,
            "handlers": handlers,
            "meter": meter,
            "clock": clock,
        }
    ]
    call = runtime.calls[0]
    assert call["history"] is history  # noqa: S101 pytest assertion
    assert call["handlers"] is handlers  # noqa: S101 pytest assertion
    assert call["meter"] is meter  # noqa: S101 pytest assertion
    assert call["clock"] is clock  # noqa: S101 pytest assertion
