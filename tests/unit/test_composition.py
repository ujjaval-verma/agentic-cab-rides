"""composition.py builds each surface's dependencies from the one tool catalog.

The REPL and scenario runtimes are checked for their filesystem layout, their
clock, the confirmation channel each gated handler receives (invariant 2), and
that one meter is shared by every consumer in a session.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock, SystemClock
from agentic_cab.adapters.confirmation.cli import CLIConfirmationChannel
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.composition import (
    Runtime,
    WebDependencies,
    build_geocoder,
    build_model_runtimes,
    build_repl_runtime,
    build_scenario_runtime,
    build_web_dependencies,
    new_web_session_adapters,
)
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.tools.catalog import CATALOG, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fake_claude_cli import FakeClaudeCli
from tests._model_fakes import ScriptedBrain, api_runtimes, reply
from tests.unit._fake_clock import FakeClock

_NOMINATIM_PAYLOAD = [
    {"display_name": "1 Test St, Testville", "lat": "10.0", "lon": "20.0", "importance": 0.9}
]

_SCENARIO: dict[str, Any] = {
    "name": "unit_composition",
    "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 7},
    "confirmation": {"channel": "scripted", "script": []},
    "user_turns": ["hi"],
}


def _mock_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=_NOMINATIM_PAYLOAD))
    )


def _settings(tmp_path: Path) -> RuntimeSettings:
    return RuntimeSettings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        chat_dir=tmp_path / "chat",
        geocode_cache_dir=tmp_path / "data" / "geocode",
        geocode_fixtures_dir=tmp_path / "fixtures",
        web_port=8000,
    )


async def _gated_kwargs(rt: Runtime) -> dict[str, dict[str, Any]]:
    """What confirm_booking and cancel_booking receive through the runtime's handlers."""
    seen: dict[str, dict[str, Any]] = {}

    def _spy(name: str) -> AsyncMock:
        async def _record(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            seen[name] = kwargs
            return {}

        return AsyncMock(side_effect=_record)

    with (
        patch("agentic_cab.tools.catalog.confirm_booking", _spy("confirm")),
        patch("agentic_cab.tools.catalog.cancel_booking", _spy("cancel")),
    ):
        await rt.handlers["confirm_booking"]({"draft_id": "d1"})
        await rt.handlers["cancel_booking"]({"booking_id": "b1"})
    return seen


def _assert_catalog_wiring(rt: Runtime) -> None:
    assert list(rt.handlers) == [spec.name for spec in CATALOG]  # noqa: S101 pytest assertion
    assert rt.tools == tool_defs()  # noqa: S101 pytest assertion


# ---------- REPL ----------


def test_repl_runtime_wires_the_catalog(tmp_path: Path) -> None:
    rt = build_repl_runtime(_settings(tmp_path), channel=None)
    _assert_catalog_wiring(rt)
    assert isinstance(rt.clock, SystemClock)  # noqa: S101 pytest assertion


def test_repl_runtime_puts_state_db_under_data_dir(tmp_path: Path) -> None:
    build_repl_runtime(_settings(tmp_path), channel=None)
    assert (tmp_path / "data" / "state.db").exists()  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_runtime_geocode_cache_is_writable_under_data_dir(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "seed.json").write_text("{}")
    with patch("agentic_cab.composition.httpx.AsyncClient", return_value=_mock_http()):
        rt = build_repl_runtime(_settings(tmp_path), channel=None)
    # A lone first miss is never throttled, so no sleeper is needed.
    await rt.geocoder.geocode("somewhere new")
    assert len(list((tmp_path / "data" / "geocode").glob("*.json"))) == 2  # noqa: S101 pytest assertion
    assert [p.name for p in fixtures.iterdir()] == ["seed.json"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_runtime_defaults_to_the_cli_channel_and_one_meter(tmp_path: Path) -> None:
    rt = build_repl_runtime(_settings(tmp_path), channel=None)
    assert isinstance(rt.channel, CLIConfirmationChannel)  # noqa: S101 pytest assertion
    assert isinstance(rt.meter, InMemoryCostMeter)  # noqa: S101 pytest assertion
    seen = await _gated_kwargs(rt)
    for name in ("confirm", "cancel"):
        assert seen[name]["channel"] is rt.channel  # noqa: S101 pytest assertion
        assert seen[name]["meter"] is rt.meter  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_repl_runtime_uses_an_injected_channel(tmp_path: Path) -> None:
    clock = FrozenClock(start=datetime.fromisoformat(_SCENARIO["clock"]["start"]))
    injected = ScriptedConfirmationChannel(script=[], clock=clock)
    rt = build_repl_runtime(_settings(tmp_path), channel=injected)
    seen = await _gated_kwargs(rt)
    assert seen["confirm"]["channel"] is injected  # noqa: S101 pytest assertion
    assert seen["cancel"]["channel"] is injected  # noqa: S101 pytest assertion


# ---------- Scenarios ----------


def _scenario_runtime(tmp_path: Path, fixtures: Path) -> Runtime:
    return build_scenario_runtime(
        _SCENARIO,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=fixtures,
        http=_mock_http(),
    )


def test_scenario_runtime_starts_from_a_clean_slate(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    old_db = data_dir / f"{_SCENARIO['name']}.db"
    old_db.write_text("not a sqlite database")
    old_layer = data_dir / "scenario-geocode" / _SCENARIO["name"]
    old_layer.mkdir(parents=True)
    (old_layer / "prior-miss.json").write_text("{}")

    rt = _scenario_runtime(tmp_path, tmp_path / "fixtures")

    _assert_catalog_wiring(rt)
    assert not (old_layer / "prior-miss.json").exists()  # noqa: S101 pytest assertion
    assert isinstance(rt.store, SqliteStateStore)  # noqa: S101 pytest assertion
    assert rt.store.list_active_bookings() == []  # noqa: S101 pytest assertion
    assert isinstance(rt.clock, FrozenClock)  # noqa: S101 pytest assertion
    assert rt.clock.now() == datetime.fromisoformat(_SCENARIO["clock"]["start"])  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_scenario_runtime_gates_through_the_scripted_channel_and_one_meter(
    tmp_path: Path,
) -> None:
    rt = _scenario_runtime(tmp_path, tmp_path / "fixtures")
    assert isinstance(rt.channel, ScriptedConfirmationChannel)  # noqa: S101 pytest assertion
    assert isinstance(rt.meter, InMemoryCostMeter)  # noqa: S101 pytest assertion
    seen = await _gated_kwargs(rt)
    for name in ("confirm", "cancel"):
        assert seen[name]["channel"] is rt.channel  # noqa: S101 pytest assertion
        assert seen[name]["meter"] is rt.meter  # noqa: S101 pytest assertion


# ---------- Shared pieces ----------


def test_build_geocoder_passes_cache_kwargs(tmp_path: Path) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _record(*args: Any, **kwargs: Any) -> object:
        calls.append((args, kwargs))
        return object()

    with patch("agentic_cab.composition.GeocodeCache", side_effect=_record):
        build_geocoder(
            cache_dir=tmp_path / "cache", read_only_dirs=(tmp_path / "fx",), http=_mock_http()
        )
    assert calls == [((), {"cache_dir": tmp_path / "cache", "read_only_dirs": (tmp_path / "fx",)})]  # noqa: S101 pytest assertion


# ---------- Web (per-app dependencies) ----------


def _web_deps(tmp_path: Path, model_client: MagicMock | None = None) -> WebDependencies:
    client = model_client if model_client is not None else MagicMock()
    return build_web_dependencies(
        _settings(tmp_path),
        http_factory=_mock_http,
        model_runtimes_factory=lambda: api_runtimes(client),
    )


@pytest.mark.asyncio
async def test_web_dependencies_geocoder_goes_through_the_shared_http_client(
    tmp_path: Path,
) -> None:
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_NOMINATIM_PAYLOAD)

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    deps = build_web_dependencies(
        _settings(tmp_path),
        http_factory=lambda: http,
        model_runtimes_factory=lambda: api_runtimes(MagicMock()),
    )
    try:
        assert deps.http is http  # noqa: S101 pytest assertion
        await deps.geocoder.geocode("somewhere new")
        assert len(seen) == 1  # noqa: S101 pytest assertion
        assert deps.store.list_active_bookings() == []  # noqa: S101 pytest assertion schema applied
        assert isinstance(deps.action_log, JSONLActionLog)  # noqa: S101 pytest assertion
    finally:
        await deps.aclose()


@pytest.mark.asyncio
async def test_build_web_dependencies_geocoder_uses_injected_sleeper(tmp_path: Path) -> None:
    clock = FakeClock()
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=_NOMINATIM_PAYLOAD))
    )
    deps = build_web_dependencies(
        _settings(tmp_path),
        http_factory=lambda: http,
        model_runtimes_factory=lambda: api_runtimes(MagicMock()),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    try:
        await deps.geocoder.geocode("first miss")
        clock.now += 0.3
        await deps.geocoder.geocode("second miss")
    finally:
        await deps.aclose()

    assert clock.sleeps == [pytest.approx(0.7)]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_web_dependencies_aclose_closes_every_resource(tmp_path: Path) -> None:
    model_client = MagicMock()
    deps = _web_deps(tmp_path, model_client)

    await deps.aclose()

    assert deps.http.is_closed  # noqa: S101 pytest assertion
    with pytest.raises(sqlite3.ProgrammingError):
        deps.store.list_active_bookings()
    model_client.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_web_dependencies_aclose_continues_past_a_failing_close(tmp_path: Path) -> None:
    model_client = MagicMock()
    model_client.close.side_effect = RuntimeError("boom")
    deps = _web_deps(tmp_path, model_client)

    await deps.aclose()

    assert deps.http.is_closed  # noqa: S101 pytest assertion
    with pytest.raises(sqlite3.ProgrammingError):
        deps.store.list_active_bookings()


@pytest.mark.parametrize("failing", ["GeocodeCache", "JSONLActionLog"])
def test_web_dependencies_leave_nothing_open_when_a_mkdir_step_fails(
    tmp_path: Path, failing: str
) -> None:
    made_http: list[httpx.AsyncClient] = []
    made_models: list[MagicMock] = []
    closed_stores: list[SqliteStateStore] = []
    real_close = SqliteStateStore.close

    def _http() -> httpx.AsyncClient:
        made_http.append(_mock_http())
        return made_http[-1]

    def _model() -> MagicMock:
        made_models.append(MagicMock())
        return made_models[-1]

    def _close(self: SqliteStateStore) -> None:
        closed_stores.append(self)
        real_close(self)

    with (
        patch(f"agentic_cab.composition.{failing}", side_effect=PermissionError("denied")),
        patch.object(SqliteStateStore, "close", _close),
        pytest.raises(PermissionError, match="denied"),
    ):
        build_web_dependencies(
            _settings(tmp_path),
            http_factory=_http,
            model_runtimes_factory=lambda: api_runtimes(_model()),
        )

    assert len(closed_stores) == 1  # noqa: S101 pytest assertion
    assert all(c.is_closed for c in made_http)  # noqa: S101 pytest assertion
    for model in made_models:
        model.close.assert_called_once_with()


# ---------- Model runtimes ----------

_FAKE_KEY = "test-placeholder-not-a-key"


def test_default_settings_build_the_sdk_runtime_without_an_api_key(tmp_path: Path) -> None:
    """No ANTHROPIC_API_KEY, default settings: the SDK runtime, built with no I/O."""
    with patch("agentic_cab.adapters.model_runtime.claude_agent_sdk.query") as query:
        runtimes = build_model_runtimes(_settings(tmp_path), environ={})
        runtime = runtimes.new()
    assert isinstance(runtime, ClaudeAgentSdkRuntime)  # noqa: S101 pytest assertion
    assert isinstance(runtime, ModelRuntime)  # noqa: S101 pytest assertion
    query.assert_not_called()


def test_each_new_runtime_is_a_fresh_instance(tmp_path: Path) -> None:
    runtimes = build_model_runtimes(_settings(tmp_path), environ={})
    assert runtimes.new() is not runtimes.new()  # noqa: S101 pytest assertion


def test_api_setting_builds_the_api_runtime(tmp_path: Path) -> None:
    settings = replace(_settings(tmp_path), model_runtime="api")
    runtimes = build_model_runtimes(settings, environ={}, api_client_factory=MagicMock)
    assert isinstance(runtimes.new(), AnthropicApiRuntime)  # noqa: S101 pytest assertion


@pytest.mark.parametrize("mode", ["sdk", "api"])
def test_api_key_presence_is_logged_only_in_sdk_mode_and_never_its_value(
    tmp_path: Path, mode: str
) -> None:
    settings = replace(_settings(tmp_path), model_runtime=mode)
    with capture_logs() as logs:
        build_model_runtimes(
            settings, environ={"ANTHROPIC_API_KEY": _FAKE_KEY}, api_client_factory=MagicMock
        )
    events = [e for e in logs if e["event"] == "model_runtime.sdk.api_key_present"]
    assert len(events) == (1 if mode == "sdk" else 0)  # noqa: S101 pytest assertion
    assert _FAKE_KEY not in repr(logs)  # noqa: S101 pytest assertion


def test_no_key_event_without_a_key(tmp_path: Path) -> None:
    with capture_logs() as logs:
        build_model_runtimes(_settings(tmp_path), environ={"ANTHROPIC_API_KEY": "  "})
    assert not [e for e in logs if e["event"] == "model_runtime.sdk.api_key_present"]  # noqa: S101 pytest assertion


async def _sdk_cost_bases(tmp_path: Path, environ: dict[str, str]) -> set[str]:
    """Run one turn on the SDK runtime composition builds, over a fake Claude Code CLI."""
    real = ClaudeAgentSdkRuntime

    def _with_fake_cli(**kwargs: Any) -> ClaudeAgentSdkRuntime:
        factory = FakeClaudeCli.factory(ScriptedBrain(turns=[[reply("hi")]]))
        return real(**kwargs, transport_factory=factory)

    meter = InMemoryCostMeter()
    with patch("agentic_cab.composition.ClaudeAgentSdkRuntime", _with_fake_cli):
        runtime = build_model_runtimes(_settings(tmp_path), environ=environ).new()
    await runtime.run_turn(
        user_message="hi",
        history=[],
        tools=tool_defs(),
        handlers={},
        meter=meter,
        clock=FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC)),
    )
    return {c.cost_basis for c in meter.drain()}


@pytest.mark.asyncio
async def test_sdk_runtime_with_an_api_key_records_billed_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    bases = await _sdk_cost_bases(tmp_path, {"ANTHROPIC_API_KEY": _FAKE_KEY})
    assert bases == {"billed"}  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_sdk_runtime_without_an_api_key_records_api_equivalent_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    assert await _sdk_cost_bases(tmp_path, {}) == {"api_equivalent"}  # noqa: S101 pytest assertion
    assert await _sdk_cost_bases(tmp_path, {"ANTHROPIC_API_KEY": "  "}) == {"api_equivalent"}  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_api_runtimes_aclose_awaits_the_async_client_close(tmp_path: Path) -> None:
    client = MagicMock()
    client.close = AsyncMock()
    settings = replace(_settings(tmp_path), model_runtime="api")
    runtimes = build_model_runtimes(settings, environ={}, api_client_factory=lambda: client)
    await runtimes.aclose()
    client.close.assert_awaited_once_with()


def test_web_dependencies_open_nothing_when_the_policy_is_invalid(tmp_path: Path) -> None:
    with (
        patch("agentic_cab.composition.load_policy", side_effect=ValueError("bad policy")),
        pytest.raises(ValueError, match="bad policy"),
    ):
        _web_deps(tmp_path)
    assert list(tmp_path.iterdir()) == []  # noqa: S101 pytest assertion


def test_new_web_session_adapters_are_fresh_per_session(tmp_path: Path) -> None:
    clock = SystemClock()
    runtimes = build_model_runtimes(_settings(tmp_path), environ={})
    a = new_web_session_adapters(clock=clock, model_runtimes=runtimes)
    b = new_web_session_adapters(clock=clock, model_runtimes=runtimes)
    assert isinstance(a.model_runtime, ClaudeAgentSdkRuntime)  # noqa: S101 pytest assertion
    assert a.model_runtime is not b.model_runtime  # noqa: S101 pytest assertion
    assert isinstance(a.sim, UberSimAdapter)  # noqa: S101 pytest assertion
    assert isinstance(a.meter, InMemoryCostMeter)  # noqa: S101 pytest assertion
    assert isinstance(a.geocodes, GeocodeLedger)  # noqa: S101 pytest assertion
    assert a.sim is not b.sim  # noqa: S101 pytest assertion
    assert a.meter is not b.meter  # noqa: S101 pytest assertion
    assert a.geocodes is not b.geocodes  # noqa: S101 pytest assertion
