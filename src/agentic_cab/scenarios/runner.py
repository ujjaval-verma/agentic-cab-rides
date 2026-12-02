"""Loads a scenario YAML, wires deterministic adapters, runs the agent, writes transcript."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from anthropic import Anthropic

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.chat_history import write_chat_history
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.adapters.geocoding.nominatim import NominatimGeocoder
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.adapters.uber_sim.state_machine import DriverAvailability
from agentic_cab.adapters.uber_sim.surge import SurgeCurve
from agentic_cab.agent.loop import ToolHandler, run_turn
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.core.ids import new_session_id, new_turn_id
from agentic_cab.core.paths import session_chat_path
from agentic_cab.tools.cancel import CancelArgs, cancel_booking
from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
from agentic_cab.tools.discover import DESCRIPTION as DISCOVER_DESCRIPTION
from agentic_cab.tools.discover import DiscoverArgs, discover_options
from agentic_cab.tools.geocode import DESCRIPTION as GEOCODE_DESCRIPTION
from agentic_cab.tools.geocode import GeocodeArgs, geocode_address
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.list_active import DESCRIPTION as LIST_ACTIVE_DESCRIPTION
from agentic_cab.tools.list_active import ListActiveArgs, list_active_bookings
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from agentic_cab.tools.registry import pydantic_to_anthropic_tool
from agentic_cab.tools.track import DESCRIPTION as TRACK_DESCRIPTION
from agentic_cab.tools.track import TrackArgs, track_booking


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())  # type: ignore[no-any-return]


_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_GEOCODE_FIXTURES = _REPO_ROOT / "fixtures" / "geocode"
# Per-scenario writable geocode layers live under `<data_dir>/scenario-geocode/<name>`.
_SCENARIO_GEOCODE_SUBDIR = "scenario-geocode"


async def run_scenario(
    scenario_path: Path,
    data_dir: Path,
    log_dir: Path,
    geocode_fixtures_dir: Path | None = None,
) -> str:
    """Run a scenario end-to-end. Returns session_id."""
    scn = _load(scenario_path)
    session_id = new_session_id()
    clock = FrozenClock(start=datetime.fromisoformat(scn["clock"]["start"]))
    db_path = data_dir / f"{scn['name']}.db"
    # Each render must be fully reproducible from a clean slate. Delete any
    # leftover DB from a previous run so state does not bleed across renders.
    if db_path.exists():
        db_path.unlink()
    store = SqliteStateStore(db_path=db_path)
    store.apply_schema()
    log = JSONLActionLog(log_dir=log_dir)

    # Optional sim config: surge_curve and availability (T28)
    sim_cfg = scn.get("sim", {})
    surge_curve: SurgeCurve | None = None
    if "surge_curve" in sim_cfg:
        surge_curve = SurgeCurve.model_validate(sim_cfg["surge_curve"])
    availability: DriverAvailability | None = None
    if "availability" in sim_cfg:
        availability = DriverAvailability.model_validate(sim_cfg["availability"])

    sim = UberSimAdapter(
        store=store,
        clock=clock,
        rng_seed=sim_cfg.get("rng_seed", 0),
        surge_curve=surge_curve,
        availability=availability,
    )
    channel = ScriptedConfirmationChannel(script=scn["confirmation"]["script"], clock=clock)
    _geocode_fixtures_dir = (
        geocode_fixtures_dir if geocode_fixtures_dir is not None else _DEFAULT_GEOCODE_FIXTURES
    )
    # Committed fixtures are the only seed and stay read-only. The writable layer
    # is this scenario's own, wiped per run like its DB, so neither the live
    # web/REPL cache (`<data_dir>/geocode`) nor a previous run's miss can feed a
    # transcript.
    run_cache_dir = data_dir / _SCENARIO_GEOCODE_SUBDIR / scn["name"]
    if run_cache_dir.exists():
        shutil.rmtree(run_cache_dir)
    geocode_cache = GeocodeCache(
        cache_dir=run_cache_dir,
        read_only_dirs=(_geocode_fixtures_dir,),
    )
    http_client = httpx.AsyncClient()
    geocoder = NominatimGeocoder(cache=geocode_cache, http=http_client)

    tools = [
        pydantic_to_anthropic_tool(
            name="geocode_address",
            description=GEOCODE_DESCRIPTION,
            args_model=GeocodeArgs,
        ),
        pydantic_to_anthropic_tool(
            name="discover_options",
            description=DISCOVER_DESCRIPTION,
            args_model=DiscoverArgs,
        ),
        pydantic_to_anthropic_tool(
            name="prepare_booking",
            description="Create a booking draft from an option_id.",
            args_model=PrepareArgs,
        ),
        pydantic_to_anthropic_tool(
            name="confirm_booking",
            description="Confirm a draft (gated — user will be asked to approve).",
            args_model=ConfirmArgs,
        ),
        pydantic_to_anthropic_tool(
            name="cancel_booking",
            description=(
                "Cancel an existing booking_id. Gated — user will be asked to approve"
                " the cancellation fee. The fee depends on current ride status."
            ),
            args_model=CancelArgs,
        ),
        pydantic_to_anthropic_tool(
            name="track_booking",
            description=TRACK_DESCRIPTION,
            args_model=TrackArgs,
        ),
        pydantic_to_anthropic_tool(
            name="list_active_bookings",
            description=LIST_ACTIVE_DESCRIPTION,
            args_model=ListActiveArgs,
        ),
    ]
    turn_id = new_turn_id()
    # One CostMeter per scenario run, shared between run_turn (fills it), the
    # gated tools (drain it onto their outcome rows) and the scenario-end
    # `session_cost` row (drains the rest). Deliberately NOT added to `common` —
    # only confirm_booking and cancel_booking accept a meter.
    meter = InMemoryCostMeter()
    common: dict[str, Any] = dict(
        provider=sim,
        log=log,
        clock=clock,
        session_id=session_id,
        turn_id=turn_id,
    )

    # One geocode ledger per run: discover_options resolves stops from its ids.
    geocodes = GeocodeLedger()

    async def _geocode(a: dict[str, Any]) -> dict[str, Any]:
        return await geocode_address(
            GeocodeArgs(**a),
            geocoder=geocoder,
            ledger=geocodes,
            log=log,
            clock=clock,
            session_id=session_id,
            turn_id=turn_id,
        )

    async def _discover(a: dict[str, Any]) -> dict[str, Any]:
        return await discover_options(DiscoverArgs(**a), ledger=geocodes, **common)

    async def _prepare(a: dict[str, Any]) -> dict[str, Any]:
        return await prepare_booking(PrepareArgs(**a), **common)

    async def _confirm(a: dict[str, Any]) -> dict[str, Any]:
        return await confirm_booking(
            ConfirmArgs(**a),
            store=store,
            channel=channel,
            meter=meter,
            **common,
        )

    async def _cancel(a: dict[str, Any]) -> dict[str, Any]:
        return await cancel_booking(
            CancelArgs(**a),
            store=store,
            channel=channel,
            meter=meter,
            **common,
        )

    async def _track(a: dict[str, Any]) -> dict[str, Any]:
        return await track_booking(
            TrackArgs(**a),
            provider=sim,
            log=log,
            clock=clock,
            session_id=session_id,
            turn_id=turn_id,
        )

    async def _list_active(a: dict[str, Any]) -> dict[str, Any]:
        return await list_active_bookings(
            ListActiveArgs(**a),
            store=store,
            log=log,
            clock=clock,
            session_id=session_id,
            turn_id=turn_id,
        )

    handlers: dict[str, ToolHandler] = {
        "geocode_address": _geocode,
        "discover_options": _discover,
        "prepare_booking": _prepare,
        "confirm_booking": _confirm,
        "cancel_booking": _cancel,
        "track_booking": _track,
        "list_active_bookings": _list_active,
    }
    client = Anthropic()
    history: list[dict[str, Any]] = []
    try:
        for user_msg in scn["user_turns"]:
            _text, history = await run_turn(
                client,
                user_message=user_msg,
                history=history,
                tools=tools,
                handlers=handlers,
                meter=meter,
                clock=clock,
            )
    finally:
        # Record calls made after the last gated drain (the final reply, read-only
        # turns). Inside `finally` so a run that raises still logs what it spent;
        # it never raises, so the client always closes and the run's error stands.
        emit_session_cost(
            meter=meter, log=log, clock=clock, session_id=session_id, reason="scenario_end"
        )
        await http_client.aclose()

    # Persist chat for transcript renderer (one redacted JSON object per line)
    write_chat_history(session_chat_path(log_dir, session_id), history)
    return session_id
