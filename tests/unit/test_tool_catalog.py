"""tools/catalog.py declares each of the seven tools exactly once.

The catalog is the single source for name, description, args model and handler
factory. These checks pin today's tool surface (order and descriptions are part
of what the model sees, so they must not drift) and that a handler reads the
session's current turn_id when it is called, not when it is built.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.adapters.geocoding.nominatim import NominatimGeocoder
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.ids import new_session_id, new_turn_id
from agentic_cab.core.ports import CostMeter
from agentic_cab.core.types import AddressRef, BookingStatus, RideIntent
from agentic_cab.tools.catalog import CATALOG, ToolHandler, build_handlers, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.registry import pydantic_to_anthropic_tool
from tests._fakes import ALLOW_ALL

_NAMES = [
    "geocode_address",
    "discover_options",
    "prepare_booking",
    "confirm_booking",
    "cancel_booking",
    "track_booking",
    "list_active_bookings",
]

_DESCRIPTIONS = {
    "geocode_address": (
        "Resolve an address query to {geocode_id, formatted, lat, lng, confidence}. "
        "Pass each stop's geocode_id to discover_options. "
        "confidence<0.5 + non-zero alternates_count means the address is ambiguous "
        "— ask the user to clarify."
    ),
    "discover_options": (
        "Find available ride options for a pickup→dropoff intent. Pass the geocode_id "
        "that geocode_address returned for each stop — never address text or coordinates."
    ),
    "prepare_booking": "Create a booking draft from an option_id.",
    "confirm_booking": "Confirm a draft (gated — user will be asked to approve).",
    "cancel_booking": (
        "Cancel an existing booking_id. Gated — user will be asked to approve"
        " the cancellation fee. The fee depends on current ride status."
    ),
    "track_booking": (
        "Returns current status of an existing booking_id. Not gated; records any status"
        " change the provider reports."
    ),
    "list_active_bookings": (
        "Read-only: list bookings not yet completed/cancelled/failed."
        ' Use to recover booking_ids the user references obliquely ("my ride").'
    ),
}


def test_catalog_has_seven_unique_names_in_order() -> None:
    names = [spec.name for spec in CATALOG]
    assert names == _NAMES  # noqa: S101 pytest assertion
    assert len(set(names)) == len(names)  # noqa: S101 pytest assertion


def test_tool_defs_are_built_from_each_spec() -> None:
    expected = [
        pydantic_to_anthropic_tool(
            name=spec.name, description=spec.description, args_model=spec.args_model
        )
        for spec in CATALOG
    ]
    assert tool_defs() == expected  # noqa: S101 pytest assertion


def test_descriptions_are_unchanged() -> None:
    assert {spec.name: spec.description for spec in CATALOG} == _DESCRIPTIONS  # noqa: S101 pytest assertion


_SESSION_ID = new_session_id()


def _handlers(tmp_path: Path, meter: CostMeter, turn_id_ref: list[str]) -> dict[str, ToolHandler]:
    clock = FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db")
    store.apply_schema()
    return build_handlers(
        sim=UberSimAdapter(clock=clock, rng_seed=1),
        store=store,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=clock,
        policy=ALLOW_ALL,
        channel=ScriptedConfirmationChannel(script=[], clock=clock),
        geocoder=NominatimGeocoder(
            cache=GeocodeCache(cache_dir=tmp_path / "geocode"), http=MagicMock()
        ),
        geocodes=GeocodeLedger(),
        meter=meter,
        session_id=_SESSION_ID,
        turn_id_ref=turn_id_ref,
    )


def test_build_handlers_keys_match_catalog(tmp_path: Path, meter: CostMeter) -> None:
    handlers = _handlers(tmp_path, meter, [new_turn_id()])
    assert list(handlers) == [spec.name for spec in CATALOG]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_handler_reads_turn_id_at_call_time(tmp_path: Path, meter: CostMeter) -> None:
    first, second = new_turn_id(), new_turn_id()
    turn_id_ref = [first]
    handlers = _handlers(tmp_path, meter, turn_id_ref)

    await handlers["list_active_bookings"]({})
    turn_id_ref[0] = second
    await handlers["list_active_bookings"]({})

    rows = JSONLActionLog(log_dir=tmp_path / "logs").read(_SESSION_ID)
    requested = [r["turn_id"] for r in rows if r["kind"] == "requested"]
    assert requested == [first, second]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_handler_persists_through_session_store(
    tmp_path: Path, meter: CostMeter
) -> None:
    """The track_booking handler is wired to the session's StateStore."""
    clock = FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db")
    store.apply_schema()
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    handlers = build_handlers(
        sim=sim,
        store=store,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=clock,
        policy=ALLOW_ALL,
        channel=ScriptedConfirmationChannel(script=[], clock=clock),
        geocoder=NominatimGeocoder(
            cache=GeocodeCache(cache_dir=tmp_path / "geocode"), http=MagicMock()
        ),
        geocodes=GeocodeLedger(),
        meter=meter,
        session_id=_SESSION_ID,
        turn_id_ref=[new_turn_id()],
    )
    pickup = AddressRef(raw="A", formatted="A", lat=37.7749, lng=-122.4194, confidence=1.0)
    dropoff = AddressRef(raw="B", formatted="B", lat=37.7849, lng=-122.4094, confidence=1.0)
    options = await sim.discover(RideIntent(pickup=pickup, dropoff=dropoff, when="now"))
    draft = await sim.prepare(options[0].option_id)
    store.put_draft(draft)
    booking = await sim.confirm(draft, idempotency_key="K-catalog-track")
    store.put_booking(booking)
    clock.tick(timedelta(seconds=90))

    result = await handlers["track_booking"]({"booking_id": booking.booking_id})

    assert result["status"] == "driver_arriving"  # noqa: S101 pytest assertion
    stored = store.get_booking(booking.booking_id)
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.DRIVER_ARRIVING  # noqa: S101 pytest assertion
