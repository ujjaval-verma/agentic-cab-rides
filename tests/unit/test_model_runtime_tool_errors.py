"""The tool-exception contract (`core/ports.py::ModelRuntime`), on each runtime.

When a catalog handler raises, the turn ends with that exception: no other
handler runs, the model is not called again, no history comes back, and the
model calls made before the failure stay on the meter.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.core.constants import AGENT_MAX_TOKENS, MODEL_ID
from agentic_cab.tools.catalog import tool_defs
from tests._model_fakes import FakeAsyncAnthropic, ScriptedBrain, call, released_by, reply, tools

_START = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)


def _geocode_then_discover_brain() -> ScriptedBrain:
    """One response asking for geocode_address and discover_options together."""
    return ScriptedBrain(
        turns=[
            [
                tools(
                    call("geocode_address", query="A"),
                    call("discover_options", pickup_geocode_id="g1", dropoff_geocode_id="g2"),
                ),
                reply("never reached"),
            ]
        ]
    )


class _Handlers:
    """geocode raises `error`; discover records that it ran."""

    def __init__(self) -> None:
        self.error = RuntimeError("boom")
        self.discover_calls: list[dict[str, Any]] = []

    async def geocode(self, _args: dict[str, Any]) -> dict[str, Any]:
        raise self.error

    async def discover(self, args: dict[str, Any]) -> dict[str, Any]:
        self.discover_calls.append(args)
        return {"options": []}

    def mapping(self) -> dict[str, Any]:
        return {"geocode_address": self.geocode, "discover_options": self.discover}


def _api_runtime(client: FakeAsyncAnthropic) -> AnthropicApiRuntime:
    return AnthropicApiRuntime(
        client,  # type: ignore[arg-type]
        model=MODEL_ID,
        system_prompt="system",
        max_tokens=AGENT_MAX_TOKENS,
    )


async def test_api_handler_exception_ends_turn() -> None:
    client = FakeAsyncAnthropic(_geocode_then_discover_brain())
    handlers = _Handlers()
    meter = InMemoryCostMeter()

    with pytest.raises(RuntimeError) as excinfo:
        await _api_runtime(client).run_turn(
            user_message="Book a ride",
            history=[],
            tools=tool_defs(),
            handlers=handlers.mapping(),
            meter=meter,
            clock=FrozenClock(start=_START),
        )

    assert excinfo.value is handlers.error  # noqa: S101 pytest assertion
    assert handlers.discover_calls == []  # noqa: S101 pytest assertion
    assert len(client.calls) == 1  # noqa: S101 pytest assertion
    assert len(meter.drain()) == 1  # noqa: S101 pytest assertion


async def test_api_runtime_does_not_block_the_loop() -> None:
    """`create` awaits an event only a sibling task sets: the turn ends only if the
    loop stays free while the model call is pending."""
    release = asyncio.Event()
    client = FakeAsyncAnthropic(
        ScriptedBrain(turns=[[reply("hello")]]), before_create=released_by(release)
    )

    async def _release_soon() -> None:
        await asyncio.sleep(0)
        release.set()

    sibling = asyncio.create_task(_release_soon())
    text, history = await asyncio.wait_for(
        _api_runtime(client).run_turn(
            user_message="hi",
            history=[],
            tools=[],
            handlers={},
            meter=InMemoryCostMeter(),
            clock=FrozenClock(start=_START),
        ),
        timeout=5,
    )
    await sibling

    assert text == "hello"  # noqa: S101 pytest assertion
    assert history[0] == {"role": "user", "content": "hi"}  # noqa: S101 pytest assertion
