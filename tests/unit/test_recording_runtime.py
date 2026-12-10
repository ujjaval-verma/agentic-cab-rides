"""`RecordingRuntime` aliases tool results in slot (start) order, as replay does.

Replay runs a step's calls one by one in the order they started and mints each
`@id:N` from the results in that order. So a recording of calls that ran in
parallel and completed out of order must still alias them in start order.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.recording import RecordingRuntime
from agentic_cab.core.ports import Clock, CostMeter, ToolCallable
from agentic_cab.core.types import LLMCall

_MODEL = "model-x"
_PROMPT = "system"
_TOOLS: list[dict[str, Any]] = [
    {"name": "slow", "description": "d", "input_schema": {"type": "object"}},
    {"name": "fast", "description": "d", "input_schema": {"type": "object"}},
]
_SLOW_ID = "01HZZZZZZZZZZZZZZZZZZZZZZA"
_FAST_ID = "01HZZZZZZZZZZZZZZZZZZZZZZB"
_CALL = LLMCall(
    provider="claude-agent-sdk",
    model=_MODEL,
    input_tokens=1,
    output_tokens=1,
    cost_microcents=1,
    latency_ms=1,
    cost_basis="api_equivalent",
)


class _ParallelRuntime:
    """Starts `slow` then `fast` concurrently; `fast` completes first."""

    def close(self: Self) -> None:
        return None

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
        meter.record(_CALL)
        # `slow` starts first and blocks until `fast` (started second) has run.
        await asyncio.gather(handlers["slow"]({}), handlers["fast"]({}))
        return "done", [*history, {"role": "user", "content": user_message}]


def _handlers(release: asyncio.Event) -> dict[str, ToolCallable]:
    async def _slow(_args: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        return {"id": _SLOW_ID}

    async def _fast(_args: dict[str, Any]) -> dict[str, Any]:
        release.set()
        return {"id": _FAST_ID}

    return {"slow": _slow, "fast": _fast}


def _no_hits(_text: str) -> list[str]:
    return []


@pytest.mark.asyncio
async def test_results_completed_out_of_order_are_aliased_in_slot_order(tmp_path: Path) -> None:
    recorder = RecordingRuntime(
        _ParallelRuntime(), scenario="parallel", model=_MODEL, system_prompt=_PROMPT, scan=_no_hits
    )
    await recorder.run_turn(
        user_message="go",
        history=[],
        tools=_TOOLS,
        handlers=_handlers(asyncio.Event()),
        meter=InMemoryCostMeter(),
        clock=FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC)),
    )
    recorder.save(tmp_path)

    (turn,) = [json.loads(line) for line in (tmp_path / "turns.jsonl").read_text().splitlines()]
    (step,) = turn["steps"]
    assert [(c["name"], c["result"]) for c in step["tool_calls"]] == [  # noqa: S101 pytest assertion
        ("slow", {"id": "@id:0"}),
        ("fast", {"id": "@id:1"}),
    ]
