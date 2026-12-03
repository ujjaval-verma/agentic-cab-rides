"""composition.py builds each surface's dependencies from the one tool catalog.

The REPL and scenario runtimes are checked for their filesystem layout, their
clock, the confirmation channel each gated handler receives (invariant 2), and
that one meter is shared by every consumer in a session.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.clock import FrozenClock, SystemClock
from agentic_cab.adapters.confirmation.cli import CLIConfirmationChannel
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.composition import (
    Runtime,
    build_geocoder,
    build_model_runtime,
    build_repl_runtime,
    build_scenario_runtime,
    new_web_session_adapters,
)
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.tools.catalog import CATALOG, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger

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
    with patch("agentic_cab.adapters.geocoding.nominatim.asyncio.sleep", new=AsyncMock()):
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


# ---------- Model runtime ----------

_FAKE_KEY_VALUE = "not-a-real-key-value"


def test_default_settings_build_the_sdk_runtime_with_no_api_key() -> None:
    """No ANTHROPIC_API_KEY, no error, no I/O: the SDK runtime is lazy."""
    with capture_logs() as logs:
        runtime = build_model_runtime(RuntimeSettings.from_env({}), environ={})
    assert isinstance(runtime, ClaudeAgentSdkRuntime)  # noqa: S101 pytest assertion
    assert runtime.model == MODEL_ID  # noqa: S101 pytest assertion
    assert runtime.system_prompt == SYSTEM_PROMPT  # noqa: S101 pytest assertion
    assert [e for e in logs if e["event"] == "model_runtime.sdk.api_key_present"] == []  # noqa: S101 pytest assertion


def test_api_setting_builds_the_api_runtime() -> None:
    settings = RuntimeSettings.from_env({"AGENTIC_CAB_MODEL_RUNTIME": "api"})
    with patch("agentic_cab.composition.AsyncAnthropic") as client_cls:
        runtime = build_model_runtime(settings, environ={})
    assert isinstance(runtime, AnthropicApiRuntime)  # noqa: S101 pytest assertion
    client_cls.assert_called_once_with()


def test_api_key_present_warning_fires_in_sdk_mode_only_without_the_value() -> None:
    environ = {"ANTHROPIC_API_KEY": _FAKE_KEY_VALUE}
    with capture_logs() as sdk_logs:
        build_model_runtime(RuntimeSettings.from_env({}), environ=environ)
    [event] = [e for e in sdk_logs if e["event"] == "model_runtime.sdk.api_key_present"]
    assert _FAKE_KEY_VALUE not in repr(event)  # noqa: S101 pytest assertion

    api = RuntimeSettings.from_env({"AGENTIC_CAB_MODEL_RUNTIME": "api"})
    with capture_logs() as api_logs, patch("agentic_cab.composition.AsyncAnthropic"):
        build_model_runtime(api, environ=environ)
    assert [e for e in api_logs if e["event"] == "model_runtime.sdk.api_key_present"] == []  # noqa: S101 pytest assertion


def test_new_web_session_adapters_are_fresh_per_session(tmp_path: Path) -> None:
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()
    clock = SystemClock()
    a = new_web_session_adapters(store=store, clock=clock)
    b = new_web_session_adapters(store=store, clock=clock)
    assert isinstance(a.sim, UberSimAdapter)  # noqa: S101 pytest assertion
    assert isinstance(a.meter, InMemoryCostMeter)  # noqa: S101 pytest assertion
    assert isinstance(a.geocodes, GeocodeLedger)  # noqa: S101 pytest assertion
    assert a.sim is not b.sim  # noqa: S101 pytest assertion
    assert a.meter is not b.meter  # noqa: S101 pytest assertion
    assert a.geocodes is not b.geocodes  # noqa: S101 pytest assertion
