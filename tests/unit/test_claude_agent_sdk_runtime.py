"""`ClaudeAgentSdkRuntime`: the Agent SDK adapter, driven by `FakeAgentSdk`.

No network, no Claude Code login: `query` and the MCP server factory are fakes
that replay a script through the runtime's own tool wrappers.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import claude_agent_sdk as sdk
import httpx
import pytest
from structlog.testing import capture_logs
from structlog.typing import EventDict

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.composition import Runtime, build_scenario_runtime
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.core.pricing import price_call
from agentic_cab.tools.catalog import CATALOG, tool_defs
from tests._fakes import (
    FakeAgentSdk,
    ScriptedAnthropic,
    api_runtime,
    calls,
    normalize_ids,
    prepare_steps,
    reply,
)
from tests.unit._cost_helpers import seed_geocode_fixtures

_CLOCK = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
_SCENARIO: dict[str, Any] = {
    "name": "unit_sdk_runtime",
    "clock": {"start": "2026-12-02T09:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 7},
    "confirmation": {"channel": "scripted", "script": []},
}


def _session(tmp_path: Path, tag: str) -> Runtime:
    return build_scenario_runtime(
        _SCENARIO,
        data_dir=tmp_path / tag / "data",
        log_dir=tmp_path / tag / "logs",
        geocode_fixtures_dir=seed_geocode_fixtures(tmp_path / tag / "fixtures"),
        http=httpx.AsyncClient(),
    )


async def _turn(runtime: ModelRuntime, rt: Runtime, message: str = "hi") -> tuple[str, Any]:
    return await runtime.run_turn(
        user_message=message,
        history=[],
        tools=rt.tools,
        handlers=rt.handlers,
        meter=rt.meter,
        clock=rt.clock,
    )


def _no_tools_kwargs(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "history": [],
        "tools": [],
        "handlers": {},
        "meter": InMemoryCostMeter(),
        "clock": FrozenClock(start=_CLOCK),
    }
    return {**kwargs, **overrides}


def test_sdk_runtime_satisfies_the_port() -> None:
    assert isinstance(FakeAgentSdk([]).runtime(), ModelRuntime)  # noqa: S101 pytest assertion


async def test_options_replace_claude_code_defaults_with_the_agents_own(tmp_path: Path) -> None:
    fake = FakeAgentSdk([reply("hello")])
    await _turn(fake.runtime(), _session(tmp_path, "a"))

    [options] = fake.options
    assert isinstance(options.system_prompt, str)  # noqa: S101 pytest assertion
    assert options.system_prompt == SYSTEM_PROMPT  # noqa: S101 pytest assertion
    assert options.tools == []  # noqa: S101 pytest assertion
    assert options.setting_sources == []  # noqa: S101 pytest assertion
    assert options.allowed_tools == ["mcp__cab__*"]  # noqa: S101 pytest assertion
    assert isinstance(options.mcp_servers, dict)  # noqa: S101 pytest assertion
    assert set(options.mcp_servers) == {"cab"}  # noqa: S101 pytest assertion
    assert options.strict_mcp_config is True  # noqa: S101 pytest assertion
    assert options.model == MODEL_ID  # noqa: S101 pytest assertion
    assert options.resume is None  # noqa: S101 pytest assertion


async def test_only_catalog_tools_are_exposed(tmp_path: Path) -> None:
    fake = FakeAgentSdk([reply("hello")])
    await _turn(fake.runtime(), _session(tmp_path, "a"))

    [(server_name, tools)] = fake.server_calls
    assert server_name == "cab"  # noqa: S101 pytest assertion
    assert [t.name for t in tools] == [spec.name for spec in CATALOG]  # noqa: S101 pytest assertion
    defs = {d["name"]: d for d in tool_defs()}
    for t in tools:
        assert t.description == defs[t.name]["description"]  # noqa: S101 pytest assertion
        assert t.input_schema == defs[t.name]["input_schema"]  # noqa: S101 pytest assertion


async def test_tool_result_text_is_byte_identical_to_the_api_path() -> None:
    result = {"status": "ok", "when": _CLOCK, "n": 1, "nested": {"a": [1, 2]}}

    async def _handler(_args: dict[str, Any]) -> dict[str, Any]:
        return result

    tools = [{"name": "probe", "description": "d", "input_schema": {"type": "object"}}]
    handlers = {"probe": _handler}
    steps = [calls(("probe", {})), reply("done")]

    fake = FakeAgentSdk(list(steps))
    await fake.runtime().run_turn(
        user_message="go", **_no_tools_kwargs(tools=tools, handlers=handlers)
    )
    _text, api_history = await api_runtime(ScriptedAnthropic(list(steps))).run_turn(
        user_message="go", **_no_tools_kwargs(tools=tools, handlers=handlers)
    )
    api_content = api_history[2]["content"][0]["content"]

    assert fake.tool_result_texts == [api_content]  # noqa: S101 pytest assertion
    assert api_content == json.dumps(result, default=str)  # noqa: S101 pytest assertion


_BLOCK_KEYS = {"type", "text", "id", "name", "input", "tool_use_id", "content", "is_error"}


def _project(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each block's protocol keys only (the API path's `model_dump()` adds SDK extras)."""
    out: list[dict[str, Any]] = []
    for msg in history:
        content = msg["content"]
        if isinstance(content, list):
            content = [
                {k: v for k, v in block.items() if k in _BLOCK_KEYS and v is not None}
                for block in content
            ]
        out.append({"role": msg["role"], "content": content})
    return normalize_ids(out)


async def test_history_matches_the_api_runtime_for_the_same_turn(tmp_path: Path) -> None:
    steps = [*prepare_steps(), reply("Ready to confirm.")]

    fake = FakeAgentSdk(list(steps))
    sdk_text, sdk_history = await _turn(fake.runtime(), _session(tmp_path, "sdk"), "book")
    api_text, api_history = await _turn(
        api_runtime(ScriptedAnthropic(list(steps))), _session(tmp_path, "api"), "book"
    )

    assert sdk_text == api_text == "Ready to confirm."  # noqa: S101 pytest assertion
    assert [m["role"] for m in sdk_history] == ["user", *["assistant", "user"] * 4, "assistant"]  # noqa: S101 pytest assertion
    assert _project(sdk_history) == _project(api_history)  # noqa: S101 pytest assertion


async def test_one_llm_call_per_turn_from_result_usage_and_turn_two_resumes(
    tmp_path: Path,
) -> None:
    usage = {
        "input_tokens": 120,
        "output_tokens": 30,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 8,
    }
    fake = FakeAgentSdk([*prepare_steps(), reply("one"), reply("two")], usage=usage)
    runtime = fake.runtime()
    rt = _session(tmp_path, "a")

    await _turn(runtime, rt)
    [call] = rt.meter.drain()
    assert call.provider == "claude-agent-sdk"  # noqa: S101 pytest assertion
    assert call.model == MODEL_ID  # noqa: S101 pytest assertion
    assert (call.input_tokens, call.output_tokens) == (120, 30)  # noqa: S101 pytest assertion
    assert call.cache_read_input_tokens == 40  # noqa: S101 pytest assertion
    assert call.cache_creation_input_tokens == 8  # noqa: S101 pytest assertion
    assert call.cost_microcents == price_call(  # noqa: S101 pytest assertion
        model=MODEL_ID,
        input_tokens=120,
        output_tokens=30,
        cache_read_input_tokens=40,
        cache_creation_input_tokens=8,
    )

    await _turn(runtime, rt)
    assert len(rt.meter.drain()) == 1  # noqa: S101 pytest assertion
    assert fake.options[0].resume is None  # noqa: S101 pytest assertion
    assert fake.options[1].resume == "sdk-session-1"  # noqa: S101 pytest assertion


async def test_missing_cache_fields_in_result_usage_default_to_zero() -> None:
    fake = FakeAgentSdk([reply("hi")], usage={"input_tokens": 5, "output_tokens": 1})
    meter = InMemoryCostMeter()
    await fake.runtime().run_turn(user_message="hi", **_no_tools_kwargs(meter=meter))
    [call] = meter.drain()
    assert call.cache_read_input_tokens == 0  # noqa: S101 pytest assertion
    assert call.cache_creation_input_tokens == 0  # noqa: S101 pytest assertion


async def test_construction_is_lazy() -> None:
    fake = FakeAgentSdk([reply("hi")])
    runtime = fake.runtime()
    assert fake.options == []  # noqa: S101 pytest assertion
    assert fake.server_calls == []  # noqa: S101 pytest assertion
    await runtime.run_turn(user_message="hi", **_no_tools_kwargs())
    assert len(fake.options) == 1  # noqa: S101 pytest assertion


def test_default_construction_touches_nothing() -> None:
    """With the real SDK defaults, building a runtime spawns nothing and checks no auth."""
    runtime = ClaudeAgentSdkRuntime(model=MODEL_ID, system_prompt=SYSTEM_PROMPT)
    assert runtime.model == MODEL_ID  # noqa: S101 pytest assertion


async def test_concurrent_turns_on_one_instance_run_one_after_the_other() -> None:
    fake = FakeAgentSdk([reply("one"), reply("two")])
    runtime = fake.runtime()
    await asyncio.gather(
        runtime.run_turn(user_message="a", **_no_tools_kwargs()),
        runtime.run_turn(user_message="b", **_no_tools_kwargs()),
    )
    assert fake.max_active == 1  # noqa: S101 pytest assertion
    assert fake.options[1].resume == "sdk-session-1"  # noqa: S101 pytest assertion


def _stale_warnings(logs: list[EventDict]) -> list[EventDict]:
    return [e for e in logs if e["event"] == "model_runtime.stale_history"]


async def test_history_it_returned_is_accepted_without_warning() -> None:
    runtime = FakeAgentSdk([reply("one"), reply("two")]).runtime()
    _text, history = await runtime.run_turn(user_message="a", **_no_tools_kwargs())
    with capture_logs() as logs:
        await runtime.run_turn(user_message="b", **_no_tools_kwargs(history=history))
    assert _stale_warnings(logs) == []  # noqa: S101 pytest assertion


async def test_stale_history_warns_and_the_turn_still_resumes_the_session() -> None:
    """Two web POSTs both read the pre-turn history; the second must not fail."""
    fake = FakeAgentSdk([reply("one"), reply("two")])
    runtime = fake.runtime()
    await runtime.run_turn(user_message="a", **_no_tools_kwargs())
    with capture_logs() as logs:
        text, history = await runtime.run_turn(user_message="secret b", **_no_tools_kwargs())

    [warning] = _stale_warnings(logs)
    assert warning["log_level"] == "warning"  # noqa: S101 pytest assertion
    assert (warning["history_len"], warning["expected_len"]) == (0, 2)  # noqa: S101 pytest assertion
    assert "secret b" not in json.dumps(warning)  # noqa: S101 pytest assertion
    assert text == "two"  # noqa: S101 pytest assertion
    assert history[0] == {"role": "user", "content": "secret b"}  # noqa: S101 pytest assertion
    assert fake.options[1].resume == "sdk-session-1"  # noqa: S101 pytest assertion


async def test_first_turn_with_prior_history_warns() -> None:
    prior = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}]
    runtime = FakeAgentSdk([reply("one")]).runtime()
    with capture_logs() as logs:
        await runtime.run_turn(user_message="a", **_no_tools_kwargs(history=prior))
    [warning] = _stale_warnings(logs)
    assert (warning["history_len"], warning["expected_len"]) == (2, 0)  # noqa: S101 pytest assertion


async def test_real_server_factory_builds_an_in_process_server(tmp_path: Path) -> None:
    fake = FakeAgentSdk([reply("hi")])
    runtime = ClaudeAgentSdkRuntime(model=MODEL_ID, system_prompt=SYSTEM_PROMPT, query=fake.query)
    fake.server_calls.append(("cab", []))  # the fake replays no tools here

    await _turn(runtime, _session(tmp_path, "a"))

    [options] = fake.options
    assert isinstance(options.mcp_servers, dict)  # noqa: S101 pytest assertion
    server: dict[str, Any] = dict(options.mcp_servers["cab"])
    assert server["type"] == "sdk"  # noqa: S101 pytest assertion
    assert server["name"] == "cab"  # noqa: S101 pytest assertion


def _scripted_runtime(query: Any) -> ClaudeAgentSdkRuntime:
    """A runtime over a hand-written `query` generator and a no-op server factory."""
    return ClaudeAgentSdkRuntime(
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        query=cast(Any, query),
        server_factory=cast(Any, lambda *_a, **_k: {}),
    )


def _error_result() -> sdk.ResultMessage:
    return sdk.ResultMessage(
        subtype="error_during_execution",
        duration_ms=1,
        duration_api_ms=1,
        is_error=True,
        num_turns=1,
        session_id="s",
        usage={"input_tokens": 3, "output_tokens": 0},
    )


async def test_failed_turn_raises_after_recording_its_cost() -> None:
    async def _query(**_kwargs: Any) -> Any:
        yield _error_result()

    meter = InMemoryCostMeter()
    with pytest.raises(RuntimeError, match="error_during_execution"):
        await _scripted_runtime(_query).run_turn(user_message="hi", **_no_tools_kwargs(meter=meter))
    assert len(meter.drain()) == 1  # noqa: S101 pytest assertion


async def test_failed_turn_closes_the_query_stream_before_raising() -> None:
    """The CLI subprocess is torn down at once, not left to garbage collection."""
    closed: list[bool] = []

    async def _query(**_kwargs: Any) -> Any:
        try:
            yield _error_result()
            yield sdk.AssistantMessage(content=[], model=MODEL_ID)
        finally:
            closed.append(True)

    with pytest.raises(RuntimeError, match="error_during_execution"):
        await _scripted_runtime(_query).run_turn(user_message="hi", **_no_tools_kwargs())
    assert closed == [True]  # noqa: S101 pytest assertion


async def test_cancelled_turn_closes_the_query_stream() -> None:
    closed: list[bool] = []
    started = asyncio.Event()

    async def _query(**_kwargs: Any) -> Any:
        try:
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text="thinking")], model=MODEL_ID)
            started.set()
            await asyncio.Event().wait()
            yield sdk.AssistantMessage(content=[], model=MODEL_ID)
        finally:
            closed.append(True)

    task = asyncio.create_task(
        _scripted_runtime(_query).run_turn(user_message="hi", **_no_tools_kwargs())
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]  # noqa: S101 pytest assertion
