"""`ClaudeAgentSdkRuntime` through the real SDK `query()` loop and a fake Claude Code CLI.

`FakeClaudeCli` plays the CLI side of the stream-json control protocol, so tool
calls go through the SDK's real MCP bridge and `create_sdk_mcp_server`'s real
`run_tool`. No subprocess, no network, no Claude Code login.
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ResultMessage,
    SystemMessage,
    create_sdk_mcp_server,
    query,
)
from structlog.testing import capture_logs

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.adapters.model_runtime.claude_agent_sdk import (
    ClaudeAgentSdkRuntime,
    ToolCallRejected,
)
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import AGENT_MAX_TOKENS, MODEL_ID
from agentic_cab.core.pricing import price_call
from agentic_cab.tools.catalog import CATALOG, tool_defs
from tests._fake_claude_cli import CliLog, FakeClaudeCli, FakeCliCrashError
from tests._model_fakes import (
    FakeAsyncAnthropic,
    ScriptedBrain,
    StepUsage,
    call,
    reply,
    tools,
)

_START = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test here runs against a throwaway Claude Code config dir, never `~/.claude`."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _transcripts(config_dir: Path) -> list[Path]:
    return sorted((config_dir / "projects").rglob("*.jsonl"))


def _fork_id(n: int) -> str:
    """The n-th (1-based) fork id `_runtime`'s factory hands out."""
    return str(uuid.UUID(int=1000 + n))


def _runtime(brain: ScriptedBrain, log: CliLog) -> ClaudeAgentSdkRuntime:
    counter = itertools.count(1)
    return ClaudeAgentSdkRuntime(
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        transport_factory=FakeClaudeCli.factory(brain, log),
        session_id_factory=lambda: _fork_id(next(counter)),
    )


def _echo_handlers() -> dict[str, Any]:
    """A handler per catalog tool that returns a deterministic payload."""

    def _make(name: str) -> Any:
        async def _handle(args: dict[str, Any]) -> dict[str, Any]:
            return {"tool": name, "args": args, "id": f"{name}-id"}

        return _handle

    return {spec.name: _make(spec.name) for spec in CATALOG}


async def _turn(
    rt: Any, message: str, handlers: dict[str, Any] | None = None, meter: Any = None
) -> tuple[str, list[dict[str, Any]]]:
    return await rt.run_turn(
        user_message=message,
        history=[],
        tools=tool_defs(),
        handlers=handlers or _echo_handlers(),
        meter=meter or InMemoryCostMeter(),
        clock=FrozenClock(start=_START),
    )


async def test_options_are_pinned() -> None:
    log = CliLog()
    rt = _runtime(ScriptedBrain(turns=[[reply("hi")], [reply("again")]]), log)
    text, _ = await _turn(rt, "hello")
    await _turn(rt, "hello again")

    assert text == "hi"  # noqa: S101 pytest assertion
    opts, second = log.options
    # Each fork's id is assigned before its turn starts, so even a fork whose
    # turn dies before any message reports the id can be deleted.
    assert opts.resume is None  # noqa: S101 pytest assertion
    assert opts.session_id == _fork_id(1)  # noqa: S101 pytest assertion
    assert second.resume == _fork_id(1)  # noqa: S101 pytest assertion
    assert second.session_id == _fork_id(2)  # noqa: S101 pytest assertion
    assert second.fork_session is True  # noqa: S101 pytest assertion
    assert opts.system_prompt == SYSTEM_PROMPT  # noqa: S101 pytest assertion
    assert isinstance(opts.system_prompt, str)  # noqa: S101 pytest assertion
    assert opts.tools == []  # noqa: S101 pytest assertion
    assert opts.allowed_tools == ["mcp__cab__*"]  # noqa: S101 pytest assertion
    assert opts.setting_sources == []  # noqa: S101 pytest assertion
    assert isinstance(opts.mcp_servers, dict)  # noqa: S101 pytest assertion
    assert set(opts.mcp_servers) == {"cab"}  # noqa: S101 pytest assertion
    assert opts.mcp_servers["cab"].get("type") == "sdk"  # noqa: S101 pytest assertion
    assert opts.model == MODEL_ID  # noqa: S101 pytest assertion
    assert opts.fork_session is True  # noqa: S101 pytest assertion
    # Deliberately not redirected (moving the config dir hides the user's login,
    # a store only adds a second copy): transcripts are deleted on `close()`.
    assert opts.session_store is None  # noqa: S101 pytest assertion
    assert "CLAUDE_CONFIG_DIR" not in opts.env  # noqa: S101 pytest assertion


async def test_fake_cli_uses_the_pinned_session_id(config_dir: Path) -> None:
    """Like Claude Code's `--session-id`, a pinned `session_id` names the session."""
    pinned = str(uuid.UUID(int=99))
    log = CliLog(config_dir=config_dir)
    options = ClaudeAgentOptions(
        session_id=pinned, mcp_servers={"cab": create_sdk_mcp_server("cab", tools=[])}
    )
    cli = FakeClaudeCli(options, ScriptedBrain(turns=[[reply("hi")]]), log=log)

    messages = [m async for m in query(prompt="hello", options=options, transport=cli)]

    assert cli.session_id == pinned  # noqa: S101 pytest assertion
    assert _transcripts(config_dir) == [log.transcript(pinned)]  # noqa: S101 pytest assertion
    (init,) = [m for m in messages if isinstance(m, SystemMessage) and m.subtype == "init"]
    assert init.data["session_id"] == pinned  # noqa: S101 pytest assertion
    (result,) = [m for m in messages if isinstance(m, ResultMessage)]
    assert result.session_id == pinned  # noqa: S101 pytest assertion


async def test_mcp_tools_list_is_exactly_the_catalog() -> None:
    log = CliLog()
    await _turn(_runtime(ScriptedBrain(turns=[[reply("hi")]]), log), "hello")
    assert log.instances[0].listed_tools == [spec.name for spec in CATALOG]  # noqa: S101 pytest assertion


async def test_sdk_invalid_args_end_turn() -> None:
    """Missing required args: the SDK's jsonschema check rejects the call before
    our wrapper runs, and the runtime raises ToolCallRejected."""
    ran: list[dict[str, Any]] = []

    async def _prepare(args: dict[str, Any]) -> dict[str, Any]:
        ran.append(args)
        return {}

    log = CliLog()
    brain = ScriptedBrain(turns=[[tools(call("prepare_booking")), reply("never")]])
    handlers = {**_echo_handlers(), "prepare_booking": _prepare}

    with pytest.raises(ToolCallRejected) as excinfo:
        await _turn(_runtime(brain, log), "book", handlers)

    assert excinfo.value.tool_name == "prepare_booking"  # noqa: S101 pytest assertion
    assert ran == []  # noqa: S101 pytest assertion
    assert log.instances[0].closed  # noqa: S101 pytest assertion


def _three_step_brain() -> ScriptedBrain:
    return ScriptedBrain(
        turns=[
            [
                tools(call("geocode_address", query="A"), call("geocode_address", query="B")),
                lambda c: tools(
                    call(
                        "discover_options",
                        pickup_geocode_id=c.last("geocode_address")["id"],
                        dropoff_geocode_id=c.last("geocode_address")["id"],
                    )
                ),
                lambda c: tools(
                    call("prepare_booking", option_id=c.last("discover_options")["id"])
                ),
                reply("Prepared."),
            ]
        ]
    )


def _drop_none(value: Any) -> Any:
    """API block dumps carry `None` optionals (`citations`, `caller`); compare without them."""
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    return value


async def test_payloads_and_history_match_the_api_runtime() -> None:
    api = AnthropicApiRuntime(
        FakeAsyncAnthropic(_three_step_brain()),  # type: ignore[arg-type]
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        max_tokens=AGENT_MAX_TOKENS,
    )
    api_meter, sdk_meter = InMemoryCostMeter(), InMemoryCostMeter()
    api_text, api_history = await _turn(api, "book A to B", meter=api_meter)
    sdk_text, sdk_history = await _turn(
        _runtime(_three_step_brain(), CliLog()), "book A to B", meter=sdk_meter
    )

    assert sdk_text == api_text == "Prepared."  # noqa: S101 pytest assertion
    assert sdk_history == _drop_none(api_history)  # noqa: S101 pytest assertion
    api_calls = [
        c.model_dump(exclude={"provider", "latency_ms", "cost_basis"}) for c in api_meter.drain()
    ]
    sdk_calls = sdk_meter.drain()
    assert {c.provider for c in sdk_calls} == {"claude-agent-sdk"}  # noqa: S101 pytest assertion
    sdk_dumps = [c.model_dump(exclude={"provider", "latency_ms", "cost_basis"}) for c in sdk_calls]
    assert sdk_dumps == api_calls  # noqa: S101 pytest assertion


async def test_one_llm_call_per_message_id_even_when_split() -> None:
    """Claude Code emits one assistant frame per content block, all with the same
    message id: two tool_use blocks in one response are still one model call."""
    meter = InMemoryCostMeter()
    brain = ScriptedBrain(
        turns=[
            [
                tools(
                    call("geocode_address", query="A"),
                    call("geocode_address", query="B"),
                    usage=StepUsage(300, 40),
                ),
                reply("done", usage=StepUsage(500, 10)),
            ]
        ]
    )
    await _turn(_runtime(brain, CliLog()), "go", meter=meter)

    calls = meter.drain()
    assert [(c.input_tokens, c.output_tokens) for c in calls] == [(300, 40), (500, 10)]  # noqa: S101 pytest assertion


async def test_thinking_and_tool_use_blocks_of_one_message_record_one_call() -> None:
    """A message with a thinking block and a tool_use block arrives as two frames
    with one message id: still one model call."""
    meter = InMemoryCostMeter()
    brain = ScriptedBrain(
        turns=[
            [
                tools(
                    call("geocode_address", query="A"),
                    usage=StepUsage(300, 40),
                    thinking="Let me look that up.",
                ),
                reply("done", usage=StepUsage(500, 10)),
            ]
        ]
    )
    await _turn(_runtime(brain, CliLog()), "go", meter=meter)

    calls = meter.drain()
    assert len(calls) == 2  # noqa: S101 pytest assertion
    assert (calls[0].input_tokens, calls[0].output_tokens) == (300, 40)  # noqa: S101 pytest assertion


async def test_output_tokens_reconcile_to_result_usage() -> None:
    """Claude Code's per-message output count is a streaming placeholder; the turn's
    total is the result frame's. The final call (still pending at the result) takes
    the remainder and is priced for it."""
    meter = InMemoryCostMeter()
    log = CliLog(placeholder_output_tokens=1)
    await _turn(_runtime(_three_step_brain(), log), "book A to B", meter=meter)

    calls = meter.drain()
    assert len(calls) == 4  # noqa: S101 pytest assertion
    assert [c.output_tokens for c in calls[:3]] == [1, 1, 1]  # noqa: S101 pytest assertion
    # The scripted steps' default usage is 50 + step_index output tokens: 50+51+52+53.
    assert sum(c.output_tokens for c in calls) == 206  # noqa: S101 pytest assertion
    last = calls[-1]
    assert last.cost_microcents == price_call(  # noqa: S101 pytest assertion
        model=MODEL_ID,
        input_tokens=last.input_tokens,
        output_tokens=last.output_tokens,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


async def test_unreconcilable_output_logs_warning_and_keeps_calls() -> None:
    """Calls already recorded cannot be lowered: if the result total is below what was
    recorded, the calls stay as they are and only counts are logged."""
    meter = InMemoryCostMeter()
    brain = ScriptedBrain(
        turns=[
            [
                tools(call("geocode_address", query="A"), usage=StepUsage(300, 5)),
                reply("done", usage=StepUsage(500, 5)),
            ]
        ]
    )
    log = CliLog(placeholder_output_tokens=100)
    with capture_logs() as logs:
        await _turn(_runtime(brain, log), "go", meter=meter)

    assert [c.output_tokens for c in meter.drain()] == [100, 100]  # noqa: S101 pytest assertion
    (event,) = [e for e in logs if e["event"] == "model_runtime.sdk.output_unreconciled"]
    assert event["result_output_tokens"] == 10  # noqa: S101 pytest assertion
    assert event["recorded_output_tokens"] == 200  # noqa: S101 pytest assertion
    assert set(event) == {  # noqa: S101 pytest assertion
        "event",
        "log_level",
        "runtime",
        "result_output_tokens",
        "recorded_output_tokens",
    }


async def test_sdk_calls_default_to_api_equivalent() -> None:
    """A subscription is not billed per token: the cost is the API list price, notional."""
    meter = InMemoryCostMeter()
    await _turn(_runtime(ScriptedBrain(turns=[[reply("hi")]]), CliLog()), "go", meter=meter)

    assert {c.cost_basis for c in meter.drain()} == {"api_equivalent"}  # noqa: S101 pytest assertion


async def test_sdk_calls_carry_the_cost_basis_given_at_construction() -> None:
    meter = InMemoryCostMeter()
    rt = ClaudeAgentSdkRuntime(
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        transport_factory=FakeClaudeCli.factory(ScriptedBrain(turns=[[reply("hi")]]), CliLog()),
        cost_basis="billed",
    )
    await _turn(rt, "go", meter=meter)

    assert {c.cost_basis for c in meter.drain()} == {"billed"}  # noqa: S101 pytest assertion


async def test_construction_is_lazy_and_turns_are_serialized() -> None:
    log = CliLog()
    release = asyncio.Event()
    order: list[str] = []

    async def _geocode(args: dict[str, Any]) -> dict[str, Any]:
        order.append(f"start {args['query']}")
        if args["query"] == "first":
            await release.wait()
        order.append(f"end {args['query']}")
        return {"id": args["query"]}

    brain = ScriptedBrain(
        turns=[
            [tools(call("geocode_address", query="first")), reply("one")],
            [tools(call("geocode_address", query="second")), reply("two")],
        ]
    )
    rt = _runtime(brain, log)
    assert log.instances == []  # noqa: S101 pytest assertion

    handlers = {**_echo_handlers(), "geocode_address": _geocode}
    first = asyncio.create_task(_turn(rt, "1", handlers))
    second = asyncio.create_task(_turn(rt, "2", handlers))
    while order != ["start first"]:
        await asyncio.sleep(0.01)
    assert len(log.instances) == 1  # noqa: S101 pytest assertion
    release.set()
    assert (await first)[0] == "one"  # noqa: S101 pytest assertion
    assert (await second)[0] == "two"  # noqa: S101 pytest assertion
    assert order == ["start first", "end first", "start second", "end second"]  # noqa: S101 pytest assertion
    assert log.options[1].resume == log.instances[0].session_id  # noqa: S101 pytest assertion


async def test_fake_cli_writes_forked_transcripts(config_dir: Path) -> None:
    """The fake reproduces the leak: each forked turn writes a transcript that
    carries the whole conversation so far, raw prompt text included."""
    log = CliLog(config_dir=config_dir)
    rt = _runtime(ScriptedBrain(turns=[[reply("one")], [reply("two")]]), log)
    await _turn(rt, "first prompt")
    await _turn(rt, "second prompt")

    # Turn 1's fork is superseded (and deleted); turn 2's carries both prompts.
    (only,) = _transcripts(config_dir)
    assert only == log.transcript(_fork_id(2))  # noqa: S101 pytest assertion
    assert "first prompt" in only.read_text()  # noqa: S101 pytest assertion
    assert "second prompt" in only.read_text()  # noqa: S101 pytest assertion


def _leftover_text(config_dir: Path) -> str:
    return "".join(p.read_text() for p in config_dir.rglob("*") if p.is_file())


async def test_close_deletes_every_transcript_the_session_created(config_dir: Path) -> None:
    log = CliLog(config_dir=config_dir)
    rt = _runtime(ScriptedBrain(turns=[[reply("one")], [reply("two")]]), log)
    await _turn(rt, "Pick me up at 221B Baker Street, I am Ada Lovelace")
    await _turn(rt, "Make it a sedan")
    assert _transcripts(config_dir) == [log.transcript(_fork_id(2))]  # noqa: S101 pytest assertion

    rt.close()

    assert log.options[1].resume == log.instances[0].session_id  # noqa: S101 pytest assertion
    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion
    leftover = _leftover_text(config_dir)
    assert "Baker" not in leftover  # noqa: S101 pytest assertion
    assert "Lovelace" not in leftover  # noqa: S101 pytest assertion


async def test_close_also_deletes_a_failed_turns_fork(config_dir: Path) -> None:
    async def _boom(args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("handler failed")

    log = CliLog(config_dir=config_dir)
    brain = ScriptedBrain(
        turns=[[reply("one")], [tools(call("geocode_address", query="A")), reply("never")]]
    )
    rt = _runtime(brain, log)
    await _turn(rt, "Pick me up at 221B Baker Street")
    with pytest.raises(RuntimeError, match="handler failed"):
        await _turn(rt, "go", {**_echo_handlers(), "geocode_address": _boom})
    # The failed fork is deleted at once; turn 1's (the resume point) stays.
    assert _transcripts(config_dir) == [log.transcript(_fork_id(1))]  # noqa: S101 pytest assertion

    rt.close()

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion


async def test_only_the_resume_fork_survives_between_turns(config_dir: Path) -> None:
    async def _boom(args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("handler failed")

    log = CliLog(config_dir=config_dir)
    brain = ScriptedBrain(
        turns=[
            [reply("one")],
            [tools(call("geocode_address", query="A")), reply("never")],
            [reply("three")],
        ]
    )
    rt = _runtime(brain, log)
    await _turn(rt, "Pick me up at 221B Baker Street, I am Ada Lovelace")
    with pytest.raises(RuntimeError, match="handler failed"):
        await _turn(rt, "go", {**_echo_handlers(), "geocode_address": _boom})
    # The failed turn's fork is gone; the one turn 3 resumes from stays.
    assert _transcripts(config_dir) == [log.transcript(_fork_id(1))]  # noqa: S101 pytest assertion

    await _turn(rt, "Make it a sedan")

    # The failed turn did not move the resume pointer.
    assert log.options[2].resume == _fork_id(1)  # noqa: S101 pytest assertion
    assert _transcripts(config_dir) == [log.transcript(_fork_id(3))]  # noqa: S101 pytest assertion

    rt.close()

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion
    leftover = _leftover_text(config_dir)
    assert "Baker" not in leftover  # noqa: S101 pytest assertion
    assert "Lovelace" not in leftover  # noqa: S101 pytest assertion


async def test_a_fork_written_before_its_id_was_reported_is_deleted(config_dir: Path) -> None:
    log = CliLog(config_dir=config_dir, fail_before_init={1})
    rt = _runtime(ScriptedBrain(turns=[[reply("one")], [reply("never")]]), log)
    await _turn(rt, "Pick me up at 221B Baker Street")
    with pytest.raises(FakeCliCrashError):
        await _turn(rt, "Ada Lovelace")
    # No message ever reported turn 2's id, yet its fork is gone: the id was
    # assigned before the turn started.
    assert log.instances[1].session_id == _fork_id(2)  # noqa: S101 pytest assertion
    assert _transcripts(config_dir) == [log.transcript(_fork_id(1))]  # noqa: S101 pytest assertion

    rt.close()

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion
    assert "Lovelace" not in _leftover_text(config_dir)  # noqa: S101 pytest assertion


async def test_close_is_idempotent_and_never_raises(config_dir: Path) -> None:
    log = CliLog(config_dir=config_dir)
    rt = _runtime(ScriptedBrain(turns=[[reply("one")], [reply("two")]]), log)
    await _turn(rt, "1")
    await _turn(rt, "2")
    _transcripts(config_dir)[0].unlink()

    rt.close()
    rt.close()

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion


async def test_a_turn_still_in_flight_at_close_is_deleted_when_it_ends(config_dir: Path) -> None:
    release = asyncio.Event()
    entered = asyncio.Event()

    async def _slow(args: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"id": "g"}

    log = CliLog(config_dir=config_dir)
    rt = _runtime(
        ScriptedBrain(turns=[[tools(call("geocode_address", query="A")), reply("ok")]]), log
    )
    turn = asyncio.create_task(
        _turn(rt, "Ada Lovelace", {**_echo_handlers(), "geocode_address": _slow})
    )
    await entered.wait()
    rt.close()
    release.set()
    await turn

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion


async def test_close_mid_turn_after_prior_turns_leaves_nothing(config_dir: Path) -> None:
    """A turn that succeeds after `close()` must not keep its fork as a resume point."""
    release = asyncio.Event()
    entered = asyncio.Event()

    async def _slow(args: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"id": "g"}

    log = CliLog(config_dir=config_dir)
    brain = ScriptedBrain(
        turns=[[reply("one")], [tools(call("geocode_address", query="A")), reply("two")]]
    )
    rt = _runtime(brain, log)
    await _turn(rt, "Pick me up at 221B Baker Street")
    turn = asyncio.create_task(
        _turn(rt, "Ada Lovelace", {**_echo_handlers(), "geocode_address": _slow})
    )
    await entered.wait()
    rt.close()
    release.set()
    assert (await turn)[0] == "two"  # noqa: S101 pytest assertion

    assert _transcripts(config_dir) == []  # noqa: S101 pytest assertion
    leftover = _leftover_text(config_dir)
    assert "Baker" not in leftover  # noqa: S101 pytest assertion
    assert "Lovelace" not in leftover  # noqa: S101 pytest assertion
