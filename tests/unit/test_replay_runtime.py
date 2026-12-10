"""`ReplayRuntime`: plays recorded turns through the real handlers, and fails loudly.

Every failure mode (missing recording, manifest drift, user-message drift, tool-result
drift, more turns than recorded, turns left over) raises; nothing ever falls back to a
live model. A raising handler follows the port's tool-exception contract (a) to (e).
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.replay import ReplayRuntime
from agentic_cab.adapters.model_runtime.replay_format import (
    MODEL_PIN_CHANGED,
    SYSTEM_PROMPT_CHANGED,
    TOOL_SCHEMA_CHANGED,
    USER_TURNS_CHANGED,
    Manifest,
    ReplayFixtureMissing,
    ReplayMismatch,
    StepRecord,
    ToolCallRecord,
    TurnRecord,
    write_recording,
)
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.core.types import LLMCall

_START = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)
_MODEL = "model-x"
_PROMPT = "system"
_TOOLS: list[dict[str, Any]] = [
    {"name": "make_draft", "description": "d", "input_schema": {"type": "object"}},
    {"name": "use_draft", "description": "d", "input_schema": {"type": "object"}},
]
_USER_TURNS = ["draft please", "use it"]


def _call(n: int) -> LLMCall:
    return LLMCall(
        provider="claude-agent-sdk",
        model=_MODEL,
        input_tokens=n,
        output_tokens=1,
        cost_microcents=n,
        latency_ms=1,
        cost_basis="api_equivalent",
    )


def _turns() -> list[TurnRecord]:
    """Turn 0 mints a draft (aliased @id:0); turn 1 uses it by alias."""
    return [
        TurnRecord(
            user_message=_USER_TURNS[0],
            steps=(
                StepRecord(
                    llm_calls=(_call(1),),
                    tool_calls=(
                        ToolCallRecord(
                            name="make_draft", input={}, result={"draft_id": "@id:0", "n": 1}
                        ),
                    ),
                ),
                StepRecord(llm_calls=(_call(2),), tool_calls=()),
            ),
            final_text="Draft @id:0 ready.",
        ),
        TurnRecord(
            user_message=_USER_TURNS[1],
            steps=(
                StepRecord(
                    llm_calls=(_call(3),),
                    tool_calls=(
                        ToolCallRecord(
                            name="use_draft",
                            input={"draft_id": "@id:0"},
                            result={"status": "ok", "used": "@id:0"},
                        ),
                    ),
                ),
                StepRecord(llm_calls=(_call(4),), tool_calls=()),
            ),
            final_text="Done.",
        ),
    ]


def _write(directory: Path, turns: list[TurnRecord] | None = None, **manifest: Any) -> Path:
    kwargs: dict[str, Any] = {
        "scenario": directory.name,
        "source": "scripted-seed",
        "model": _MODEL,
        "system_prompt": _PROMPT,
        "tools": _TOOLS,
        "user_turns": _USER_TURNS,
    }
    kwargs.update(manifest)
    write_recording(directory, Manifest.build(**kwargs), turns if turns is not None else _turns())
    return directory


class _Handlers:
    """make_draft mints a fresh ULID each run; use_draft echoes the id it got."""

    def __init__(self, draft_id: str = "01KS5HMK9QJZ8PCJ92B9VM7BRZ") -> None:
        self.draft_id = draft_id
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.meter_seen: list[int] = []
        self.meter: InMemoryCostMeter | None = None

    async def make_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("make_draft", args))
        if self.meter is not None:
            self.meter_seen.append(len(self.meter.drain()))
        return {"draft_id": self.draft_id, "n": 1}

    async def use_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("use_draft", args))
        return {"status": "ok", "used": args["draft_id"]}

    def mapping(self) -> dict[str, Any]:
        return {"make_draft": self.make_draft, "use_draft": self.use_draft}


def _runtime(directory: Path, **overrides: Any) -> ReplayRuntime:
    kwargs: dict[str, Any] = {
        "model": _MODEL,
        "system_prompt": _PROMPT,
        "tools": _TOOLS,
        "user_turns": _USER_TURNS,
    }
    kwargs.update(overrides)
    return ReplayRuntime(directory, **kwargs)


async def _turn(
    runtime: ReplayRuntime,
    message: str,
    handlers: Any,
    meter: InMemoryCostMeter,
    history: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    return await runtime.run_turn(
        user_message=message,
        history=history or [],
        tools=_TOOLS,
        handlers=handlers,
        meter=meter,
        clock=FrozenClock(start=_START),
    )


def test_replay_runtime_satisfies_the_port(tmp_path: Path) -> None:
    assert isinstance(_runtime(_write(tmp_path / "s")), ModelRuntime)  # noqa: S101 pytest assertion


def test_constructor_takes_no_fallback_runtime() -> None:
    params = set(inspect.signature(ReplayRuntime).parameters)
    assert params == {"recording_dir", "model", "system_prompt", "tools", "user_turns"}  # noqa: S101 pytest assertion


async def test_replays_turns_through_the_real_handlers_with_fresh_ids(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    handlers = _Handlers()
    meter = InMemoryCostMeter()

    first, history = await _turn(runtime, _USER_TURNS[0], handlers.mapping(), meter)
    assert first == f"Draft {handlers.draft_id} ready."  # noqa: S101 pytest assertion
    text, history = await _turn(runtime, _USER_TURNS[1], handlers.mapping(), meter, history)

    assert text == "Done."  # noqa: S101 pytest assertion
    assert handlers.calls == [  # noqa: S101 pytest assertion
        ("make_draft", {}),
        ("use_draft", {"draft_id": handlers.draft_id}),
    ]
    assert [c.input_tokens for c in meter.drain()] == [1, 2, 3, 4]  # noqa: S101 pytest assertion
    runtime.assert_exhausted()
    roles = [m["role"] for m in history]
    assert roles == ["user", "assistant", "user", "assistant"] * 2  # noqa: S101 pytest assertion
    tool_use = history[1]["content"][0]
    assert tool_use["type"] == "tool_use"  # noqa: S101 pytest assertion
    assert tool_use["name"] == "make_draft"  # noqa: S101 pytest assertion
    assert history[2]["content"][0]["tool_use_id"] == tool_use["id"]  # noqa: S101 pytest assertion
    final = {"role": "assistant", "content": [{"type": "text", "text": first}]}
    assert history[3] == final  # noqa: S101 pytest assertion


async def test_model_calls_are_recorded_before_the_tools_they_asked_for(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    meter = InMemoryCostMeter()
    handlers = _Handlers()
    handlers.meter = meter
    await _turn(runtime, _USER_TURNS[0], handlers.mapping(), meter)
    assert handlers.meter_seen == [1]  # noqa: S101 pytest assertion


def test_missing_recording_fails_loudly_naming_make_record(tmp_path: Path) -> None:
    with pytest.raises(ReplayFixtureMissing, match=r"make record SCENARIO=nope"):
        _runtime(tmp_path / "nope")


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"model": "model-y"}, MODEL_PIN_CHANGED),
        ({"system_prompt": "changed"}, SYSTEM_PROMPT_CHANGED),
        ({"tools": [{**_TOOLS[0], "description": "changed"}, _TOOLS[1]]}, TOOL_SCHEMA_CHANGED),
        ({"user_turns": ["different"]}, USER_TURNS_CHANGED),
    ],
)
def test_manifest_drift_fails_loudly(tmp_path: Path, override: dict[str, Any], reason: str) -> None:
    directory = _write(tmp_path / "s")
    with pytest.raises(ReplayMismatch, match=reason):
        _runtime(directory, **override)


async def test_tool_defs_passed_to_a_turn_are_checked_too(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    with pytest.raises(ReplayMismatch, match=TOOL_SCHEMA_CHANGED):
        await runtime.run_turn(
            user_message=_USER_TURNS[0],
            history=[],
            tools=_TOOLS[:1],
            handlers=_Handlers().mapping(),
            meter=InMemoryCostMeter(),
            clock=FrozenClock(start=_START),
        )


async def test_user_message_drift_fails_loudly(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"), user_turns=None)
    handlers = _Handlers()
    with pytest.raises(ReplayMismatch, match="user message"):
        await _turn(runtime, "something else", handlers.mapping(), InMemoryCostMeter())
    assert handlers.calls == []  # noqa: S101 pytest assertion


async def test_tool_result_drift_fails_loudly(tmp_path: Path) -> None:
    async def _different(_args: dict[str, Any]) -> dict[str, Any]:
        return {"draft_id": "01KS5HMK9QJZ8PCJ92B9VM7BRZ", "n": 2}

    runtime = _runtime(_write(tmp_path / "s"))
    with pytest.raises(ReplayMismatch, match=r"tool result drift.*make_draft"):
        await _turn(
            runtime,
            _USER_TURNS[0],
            {"make_draft": _different, "use_draft": _Handlers().use_draft},
            InMemoryCostMeter(),
        )


async def test_more_turns_than_recorded_fails_loudly(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s", turns=_turns()[:1]), user_turns=None)
    handlers = _Handlers()
    meter = InMemoryCostMeter()
    await _turn(runtime, _USER_TURNS[0], handlers.mapping(), meter)
    with pytest.raises(ReplayMismatch, match="more turns than recorded"):
        await _turn(runtime, _USER_TURNS[1], handlers.mapping(), meter)


async def test_assert_exhausted_fails_when_turns_are_left(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    await _turn(runtime, _USER_TURNS[0], _Handlers().mapping(), InMemoryCostMeter())
    with pytest.raises(ReplayMismatch, match="1 of 2"):
        runtime.assert_exhausted()


async def test_unknown_recorded_tool_fails_loudly(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    with pytest.raises(ReplayMismatch, match="make_draft"):
        await _turn(runtime, _USER_TURNS[0], {}, InMemoryCostMeter())


def test_close_is_idempotent_and_never_raises(tmp_path: Path) -> None:
    runtime = _runtime(_write(tmp_path / "s"))
    runtime.close()
    runtime.close()


async def test_handler_exception_follows_the_port_contract(tmp_path: Path) -> None:
    """(a) same exception, (b) no other handler, (c) no later model call recorded,
    (d) no history, (e) earlier calls stay on the meter; the turn can be retried."""
    two_calls = TurnRecord(
        user_message=_USER_TURNS[0],
        steps=(
            StepRecord(
                llm_calls=(_call(1),),
                tool_calls=(
                    ToolCallRecord(name="make_draft", input={}, result={"draft_id": "@id:0"}),
                    ToolCallRecord(name="use_draft", input={"draft_id": "@id:0"}, result={}),
                ),
            ),
            StepRecord(llm_calls=(_call(2),), tool_calls=()),
        ),
        final_text="never",
    )
    runtime = _runtime(_write(tmp_path / "s", turns=[two_calls]), user_turns=None)
    error = RuntimeError("boom")
    ran: list[str] = []

    async def _raise(_args: dict[str, Any]) -> dict[str, Any]:
        raise error

    async def _other(_args: dict[str, Any]) -> dict[str, Any]:
        ran.append("use_draft")
        return {}

    meter = InMemoryCostMeter()
    history: list[dict[str, Any]] = [{"role": "user", "content": "earlier"}]
    with pytest.raises(RuntimeError) as excinfo:
        await _turn(
            runtime, _USER_TURNS[0], {"make_draft": _raise, "use_draft": _other}, meter, history
        )

    assert excinfo.value is error  # noqa: S101 pytest assertion
    assert ran == []  # noqa: S101 pytest assertion
    assert [c.input_tokens for c in meter.drain()] == [1]  # noqa: S101 pytest assertion
    assert history == [{"role": "user", "content": "earlier"}]  # noqa: S101 pytest assertion
    with pytest.raises(ReplayMismatch, match="0 of 1"):
        runtime.assert_exhausted()
