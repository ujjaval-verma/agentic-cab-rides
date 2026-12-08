"""Unit tests for agent/chat.py — verifies REPL wiring without a real TTY or LLM.

Strategy: inject a scripted input source, a ScriptedConfirmationChannel, a fake
Console that captures output, and a real (in-memory) SqliteStateStore + UberSimAdapter
against a FrozenClock. The Anthropic client is replaced with a stub that returns
pre-canned responses so no network calls are made.

This proves:
  - All seven tools are registered and reachable (no KeyError on dispatch).
  - The REPL exits cleanly on /quit.
  - The REPL exits cleanly on EOF (input_source returns None).
  - Chat history is persisted after each turn.
  - build_handlers exposes all seven expected handler keys.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.adapters.geocoding.nominatim import NominatimGeocoder
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.composition import run_repl
from agentic_cab.core.audit_chain import verify_chain
from agentic_cab.tools.catalog import build_handlers, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fakes import ALLOW_ALL
from tests._model_fakes import api_runtimes

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_CLOCK_START = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)


def _frozen_clock() -> FrozenClock:
    return FrozenClock(start=_CLOCK_START)


def _make_deps(tmp_path: Path) -> dict[str, Any]:
    clock = _frozen_clock()
    store = SqliteStateStore(db_path=tmp_path / "state.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    sim = UberSimAdapter(clock=clock, rng_seed=42)
    channel = ScriptedConfirmationChannel(script=[], clock=clock)
    geocode_cache = GeocodeCache(cache_dir=tmp_path / "geocode")
    geocoder = NominatimGeocoder(cache=geocode_cache, http=MagicMock())
    return {
        "sim": sim,
        "store": store,
        "log": log,
        "clock": clock,
        "channel": channel,
        "geocoder": geocoder,
    }


# ---------------------------------------------------------------------------
# Tests: build_handlers — seven keys present
# ---------------------------------------------------------------------------


def test_build_handlers_has_all_seven_tools(tmp_path: Path, meter) -> None:
    deps = _make_deps(tmp_path)
    turn_id_ref = ["T0"]
    handlers = build_handlers(
        sim=deps["sim"],
        store=deps["store"],
        log=deps["log"],
        clock=deps["clock"],
        policy=ALLOW_ALL,
        channel=deps["channel"],
        geocoder=deps["geocoder"],
        geocodes=GeocodeLedger(),
        meter=meter,
        session_id="S0",
        turn_id_ref=turn_id_ref,
    )
    expected = {
        "geocode_address",
        "discover_options",
        "prepare_booking",
        "confirm_booking",
        "cancel_booking",
        "track_booking",
        "list_active_bookings",
    }
    assert set(handlers.keys()) == expected  # noqa: S101 pytest assertion


def test_tool_defs_has_all_seven_tools() -> None:
    names = {t["name"] for t in tool_defs()}
    expected = {
        "geocode_address",
        "discover_options",
        "prepare_booking",
        "confirm_booking",
        "cancel_booking",
        "track_booking",
        "list_active_bookings",
    }
    assert names == expected  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# Stub Anthropic client
# ---------------------------------------------------------------------------


def _stub_usage(input_tokens: int = 100, output_tokens: int = 20) -> MagicMock:
    """Return a usage stub with real int attributes — the P8 cost-meter seam in
    run_turn constructs a StrictInt LLMCall from these, so a bare MagicMock
    (whose attribute access auto-vivifies further MagicMocks) will not validate.
    """
    usage = MagicMock()
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    return usage


def _stub_client_end_message(text: str = "Done.") -> MagicMock:
    """Return a stub Anthropic client whose .messages.create() immediately
    returns a final text response (stop_reason='end_turn'), so run_turn
    completes without making any real API calls.
    """
    content_block = MagicMock()
    content_block.type = "text"
    content_block.text = text

    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [content_block]
    response.usage = _stub_usage()

    client = MagicMock()
    client.messages.create.return_value = response
    return client


# ---------------------------------------------------------------------------
# Tests: run_repl wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("quit_cmd", ["/quit", "/exit"])
async def test_repl_exits_on_quit(tmp_path: Path, quit_cmd: str) -> None:
    """REPL exits cleanly when the user types /quit or /exit."""
    inputs = iter([quit_cmd])

    def _input_source() -> str | None:
        return next(inputs, None)

    from rich.console import Console

    console = Console(force_terminal=False, no_color=True)

    deps = _make_deps(tmp_path)

    with (
        patch(
            "agentic_cab.composition.build_model_runtimes",
            return_value=api_runtimes(_stub_client_end_message()),
        ),
        patch(
            "agentic_cab.composition.UberSimAdapter",
            return_value=deps["sim"],
        ),
        patch(
            "agentic_cab.composition.SqliteStateStore",
            return_value=deps["store"],
        ),
        patch(
            "agentic_cab.composition.JSONLActionLog",
            return_value=deps["log"],
        ),
        patch(
            "agentic_cab.composition.CLIConfirmationChannel",
            return_value=deps["channel"],
        ),
        patch(
            "agentic_cab.composition.NominatimGeocoder",
            return_value=deps["geocoder"],
        ),
        patch(
            "agentic_cab.composition.GeocodeCache",
            return_value=deps["geocoder"]._cache,
        ),
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=console,
            input_source=_input_source,
            channel=deps["channel"],
        )
    # If we reached here without blocking, the /quit path works.


@pytest.mark.asyncio
async def test_repl_exits_on_eof(tmp_path: Path) -> None:
    """REPL exits cleanly when input_source returns None (EOF / Ctrl-D)."""

    def _input_source() -> str | None:
        return None  # immediate EOF

    from rich.console import Console

    console = Console(force_terminal=False, no_color=True)
    deps = _make_deps(tmp_path)

    await run_repl(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=tmp_path / "geocode",
        console=console,
        input_source=_input_source,
        channel=deps["channel"],
    )


class _SpyRuntime:
    """A `ModelRuntime` that records when its session state is released."""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def run_turn(self, **_kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        raise AssertionError("no turn expected")

    def close(self) -> None:
        self.events.append("runtime.close")


@pytest.mark.asyncio
async def test_repl_exit_closes_the_session_runtime(tmp_path: Path) -> None:
    """/exit closes the session's runtime (deleting what it kept), before the source."""
    from rich.console import Console

    from agentic_cab.composition import ModelRuntimes

    events: list[str] = []

    async def _aclose() -> None:
        events.append("runtimes.aclose")

    inputs = iter(["/exit"])
    await run_repl(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=tmp_path / "geocode",
        console=Console(force_terminal=False, no_color=True),
        input_source=lambda: next(inputs, None),
        channel=_make_deps(tmp_path)["channel"],
        model_runtimes=ModelRuntimes(new=lambda: _SpyRuntime(events), aclose=_aclose),
    )

    assert events == ["runtime.close", "runtimes.aclose"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_uses_runtime_settings_paths(tmp_path: Path) -> None:
    """settings drive state.db, the chat path, and a writable cache over read-only fixtures."""
    from unittest.mock import AsyncMock

    from rich.console import Console

    from agentic_cab.core.settings import RuntimeSettings

    settings = RuntimeSettings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        chat_dir=tmp_path / "chat",
        geocode_cache_dir=tmp_path / "data" / "geocode",
        geocode_fixtures_dir=tmp_path / "fixtures",
        web_port=8000,
    )
    deps = _make_deps(tmp_path)
    cache_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _record_cache(*args: Any, **kwargs: Any) -> GeocodeCache:
        cache_calls.append((args, kwargs))
        return GeocodeCache(*args, **kwargs)

    loop_spy = AsyncMock()
    with (
        patch(
            "agentic_cab.composition.build_model_runtimes",
            return_value=api_runtimes(_stub_client_end_message()),
        ),
        patch("agentic_cab.composition.GeocodeCache", side_effect=_record_cache),
        patch("agentic_cab.composition.repl_loop", loop_spy),
    ):
        await run_repl(
            settings=settings,
            console=Console(force_terminal=False, no_color=True),
            input_source=lambda: None,
            channel=deps["channel"],
        )

    assert (tmp_path / "data" / "state.db").exists()  # noqa: S101 pytest assertion
    chat_path: Path = loop_spy.call_args.kwargs["chat_log_path"]
    assert chat_path.parent == (tmp_path / "chat").resolve()  # noqa: S101 pytest assertion
    assert cache_calls == [  # noqa: S101 pytest assertion
        (
            (),
            {
                "cache_dir": tmp_path / "data" / "geocode",
                "read_only_dirs": (tmp_path / "fixtures",),
            },
        )
    ]
    assert not (tmp_path / "fixtures").exists()  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_one_turn_persists_chat_log(tmp_path: Path) -> None:
    """One completed turn writes a .chat.jsonl file to the log directory."""
    inputs = iter(["List my active bookings please.", "/quit"])

    def _input_source() -> str | None:
        return next(inputs, None)

    from rich.console import Console

    console = Console(force_terminal=False, no_color=True)
    deps = _make_deps(tmp_path)

    stub_client = _stub_client_end_message("You have no active bookings.")

    with patch(
        "agentic_cab.composition.build_model_runtimes", return_value=api_runtimes(stub_client)
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=console,
            input_source=_input_source,
            channel=deps["channel"],
        )

    log_files = list((tmp_path / "logs").glob("*.chat.jsonl"))
    assert len(log_files) == 1, f"Expected one .chat.jsonl, got: {log_files}"  # noqa: S101 pytest assertion
    content = log_files[0].read_text()
    assert content.strip(), "chat log should not be empty after one turn"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_handler_dispatch_discover_options(tmp_path: Path) -> None:
    """discover_options dispatches through the REPL with geocode ids from a prior turn.

    Turn 1 geocodes "A" and "B"; turn 2 passes the two geocode_ids to
    discover_options. Proves the REPL holds one geocode ledger for the session and
    that discover builds its route from it — no LLM, no network (fixtures seeded).
    """
    import json

    from agentic_cab.core.types import AddressRef

    fixtures = tmp_path / "geocode"
    cache = GeocodeCache(cache_dir=fixtures)
    for query, (lat, lng) in {"A": (37.7749, -122.4194), "B": (37.7849, -122.4094)}.items():
        cache.put(
            query,
            AddressRef(
                raw=query,
                formatted=f"Stop {query}, Testville",
                lat=lat,
                lng=lng,
                confidence=0.95,
                provider_metadata={"alternates": []},
            ),
        )

    inputs = iter(["Geocode A and B.", "Now find rides.", "/quit"])

    def _input_source() -> str | None:
        return next(inputs, None)

    from rich.console import Console

    console = Console(force_terminal=False, no_color=True)
    deps = _make_deps(tmp_path)

    def _tool_use(step: int, name: str, tool_input: dict[str, Any]) -> MagicMock:
        block = MagicMock()
        block.type = "tool_use"
        block.name = name
        block.id = f"tu_{step:03d}"
        block.input = tool_input
        response = MagicMock()
        response.stop_reason = "tool_use"
        response.content = [block]
        response.usage = _stub_usage()
        return response

    def _geocode_ids(messages: list[dict[str, Any]]) -> list[str]:
        return [
            json.loads(block["content"])["geocode_id"]
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict)
            and block.get("type") == "tool_result"
            and "geocode_id" in block["content"]
        ]

    step = 0

    def _create(**kwargs: Any) -> MagicMock:
        nonlocal step
        current = step
        step += 1
        if current == 0:
            return _tool_use(current, "geocode_address", {"query": "A"})
        if current == 1:
            return _tool_use(current, "geocode_address", {"query": "B"})
        if current == 3:  # turn 2's first model call
            pickup, dropoff = _geocode_ids(kwargs["messages"])
            return _tool_use(
                current,
                "discover_options",
                {"pickup_geocode_id": pickup, "dropoff_geocode_id": dropoff},
            )
        return _end_turn_response()

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = _create

    with patch(
        "agentic_cab.composition.build_model_runtimes", return_value=api_runtimes(stub_client)
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=fixtures,
            console=console,
            input_source=_input_source,
            channel=deps["channel"],
        )

    log_files = list((tmp_path / "logs").glob("*.jsonl"))
    action_log_files = [f for f in log_files if not f.name.endswith(".chat.jsonl")]
    assert action_log_files, "Expected an action log file"  # noqa: S101 pytest assertion
    rows = [json.loads(line) for line in action_log_files[0].read_text().splitlines()]
    outcome = next(r for r in rows if r["kind"] == "outcome" and r["tool"] == "discover_options")
    assert outcome["status"] == "ok", outcome["error"]  # noqa: S101 pytest assertion
    route = outcome["result"]["options"][0]["details"]["route"]
    assert route["pickup"]["formatted"] == "Stop A, Testville"  # noqa: S101 pytest assertion
    assert route["dropoff"]["formatted"] == "Stop B, Testville"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_input", ["/exit", None], ids=["slash-exit", "eof"])
async def test_repl_exit_records_the_session_tail_as_session_cost(
    tmp_path: Path, exit_input: str | None
) -> None:
    """Calls after the last gated drain are logged as one session_cost row at exit.

    One read-only turn (list_active_bookings, then a text reply) drains nothing, so
    without the exit flush both calls would be lost. Costs are hardcoded:
    cost = input * 500 + output * 2_500 microcents (claude-opus-4-7).
    """
    import json

    from rich.console import Console

    inputs = iter(["What's active?", exit_input])

    def _input_source() -> str | None:
        return next(inputs, None)

    list_block = MagicMock()
    list_block.type = "tool_use"
    list_block.name = "list_active_bookings"
    list_block.id = "tu_list"
    list_block.input = {}
    list_response = MagicMock()
    list_response.stop_reason = "tool_use"
    list_response.content = [list_block]
    list_response.usage = _stub_usage(100, 10)  # 75_000
    final_response = _end_turn_response("Nothing active.")
    final_response.usage = _stub_usage(200, 20)  # 150_000

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = [list_response, final_response]

    with patch(
        "agentic_cab.composition.build_model_runtimes", return_value=api_runtimes(stub_client)
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=Console(force_terminal=False, no_color=True),
            input_source=_input_source,
            channel=_make_deps(tmp_path)["channel"],
        )

    action_logs = [
        f for f in (tmp_path / "logs").glob("*.jsonl") if not f.name.endswith(".chat.jsonl")
    ]
    assert len(action_logs) == 1  # noqa: S101 pytest assertion
    lines = action_logs[0].read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    seal = rows[-1]
    assert seal["kind"] == "session_seal"  # noqa: S101 pytest assertion
    assert seal["reason"] == "repl_exit"  # noqa: S101 pytest assertion
    cost = next(r for r in rows if r["kind"] == "session_cost")
    assert cost["reason"] == "repl_exit"  # noqa: S101 pytest assertion
    assert cost["cost_microcents_since_last_action"] == 225_000  # noqa: S101 pytest assertion
    calls = cost["llm_calls_since_last_action"]
    assert [(c["input_tokens"], c["output_tokens"]) for c in calls] == [(100, 10), (200, 20)]  # noqa: S101 pytest assertion
    assert [r["kind"] for r in rows].count("session_cost") == 1  # noqa: S101 pytest assertion
    assert verify_chain(seal["session_id"], lines).status == "ok"  # noqa: S101 pytest assertion


_REPL_ERROR = "terminal went away"


def _input_after_one_turn(last: str | Exception | None) -> Any:
    """Input source: one chat turn, then `last` — returned, or raised if an exception."""
    inputs = iter(["What's active?"])

    def _input_source() -> str | None:
        nxt = next(inputs, None)
        if nxt is not None:
            return nxt
        if isinstance(last, Exception):
            raise last
        return last

    return _input_source


async def _run_repl_with_failing_session_cost_log(tmp_path: Path, input_source: Any) -> None:
    from rich.console import Console

    from tests.unit._cost_helpers import SessionCostFailingLog

    with (
        patch(
            "agentic_cab.composition.build_model_runtimes",
            return_value=api_runtimes(_stub_client_end_message()),
        ),
        patch("agentic_cab.composition.JSONLActionLog", SessionCostFailingLog),
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=Console(force_terminal=False, no_color=True),
            input_source=input_source,
            channel=_make_deps(tmp_path)["channel"],
        )


@pytest.mark.asyncio
async def test_failing_session_cost_emit_does_not_mask_the_repl_error(tmp_path: Path) -> None:
    """A crash out of the REPL loop reaches the caller, not the exit-time log failure."""
    with pytest.raises(RuntimeError, match=_REPL_ERROR):
        await _run_repl_with_failing_session_cost_log(
            tmp_path, _input_after_one_turn(RuntimeError(_REPL_ERROR))
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_input", ["/exit", None], ids=["slash-exit", "eof"])
async def test_failing_session_cost_emit_does_not_break_a_clean_repl_exit(
    tmp_path: Path, exit_input: str | None
) -> None:
    """/exit and EOF still return normally when the session_cost emit fails."""
    await _run_repl_with_failing_session_cost_log(tmp_path, _input_after_one_turn(exit_input))


def _end_turn_response(text: str = "Done.") -> MagicMock:
    content_block = MagicMock()
    content_block.type = "text"
    content_block.text = text

    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [content_block]
    response.usage = _stub_usage()
    return response


def _gated_tool_use_response(tool_name: str, tool_input: dict[str, Any]) -> MagicMock:
    block = MagicMock()
    block.type = "tool_use"
    block.name = tool_name
    block.id = f"tu_{tool_name}"
    block.input = tool_input

    response = MagicMock()
    response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = _stub_usage()
    return response


@pytest.mark.asyncio
async def test_repl_uses_one_meter_instance_for_run_turn_and_both_gated_tools(
    tmp_path: Path,
) -> None:
    """run_repl must construct exactly one CostMeter and pass the SAME instance to
    run_turn and to *both* gated tools.

    Regression: a second meter in one session means the gated tools would drain
    a buffer run_turn never filled into — a silent cost-ledger data loss that no
    structural check (pyright, four-row log shape) would catch.

    The assertion deliberately lands on `confirm_booking` / `cancel_booking`
    themselves, not on `build_handlers`: build_handlers receiving the right meter
    says nothing about what the closures it builds pass onward, so a spy one layer
    up stops short of the bug. The ids below are bogus, so both tools reject before
    the gate — this test cares only about which meter instance each received.
    """
    inputs = iter(["Confirm and then cancel, please.", "/quit"])

    def _input_source() -> str | None:
        return next(inputs, None)

    from rich.console import Console

    console = Console(force_terminal=False, no_color=True)
    deps = _make_deps(tmp_path)

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = [
        _gated_tool_use_response("confirm_booking", {"draft_id": "no-such-draft"}),
        _gated_tool_use_response("cancel_booking", {"booking_id": "no-such-booking"}),
        _end_turn_response("All done."),
    ]

    import agentic_cab.agent.chat as chat_mod
    import agentic_cab.tools.catalog as catalog_mod

    captured: dict[str, Any] = {}
    real_run_turn = chat_mod.run_turn
    real_confirm_booking = catalog_mod.confirm_booking
    real_cancel_booking = catalog_mod.cancel_booking

    async def _spy_run_turn(client: Any, **kwargs: Any) -> Any:
        captured["run_turn_meter"] = kwargs["meter"]
        return await real_run_turn(client, **kwargs)

    async def _spy_confirm_booking(*args: Any, **kwargs: Any) -> Any:
        captured["confirm_booking_meter"] = kwargs["meter"]
        return await real_confirm_booking(*args, **kwargs)

    async def _spy_cancel_booking(*args: Any, **kwargs: Any) -> Any:
        captured["cancel_booking_meter"] = kwargs["meter"]
        return await real_cancel_booking(*args, **kwargs)

    with (
        patch(
            "agentic_cab.composition.build_model_runtimes", return_value=api_runtimes(stub_client)
        ),
        patch("agentic_cab.agent.chat.run_turn", side_effect=_spy_run_turn),
        patch("agentic_cab.tools.catalog.confirm_booking", side_effect=_spy_confirm_booking),
        patch("agentic_cab.tools.catalog.cancel_booking", side_effect=_spy_cancel_booking),
    ):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=console,
            input_source=_input_source,
            channel=deps["channel"],
        )

    assert "run_turn_meter" in captured, "run_turn was not called"  # noqa: S101 pytest assertion
    assert "confirm_booking_meter" in captured, "the confirm_booking handler was not reached"  # noqa: S101 pytest assertion
    assert "cancel_booking_meter" in captured, "the cancel_booking handler was not reached"  # noqa: S101 pytest assertion
    assert captured["run_turn_meter"] is captured["confirm_booking_meter"], (  # noqa: S101 pytest assertion
        "run_turn and confirm_booking must share the SAME CostMeter instance"
    )
    assert captured["run_turn_meter"] is captured["cancel_booking_meter"], (  # noqa: S101 pytest assertion
        "run_turn and cancel_booking must share the SAME CostMeter instance"
    )
