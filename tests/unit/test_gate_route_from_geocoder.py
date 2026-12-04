"""Issue criterion 2: model-supplied address text cannot reach the gate as a stop.

Drives the real composition-root handlers: geocode "A" and "B", then call
discover_options with the two geocode ids plus injected address text and far-away
coordinates, then prepare and confirm. The gate summary must name the geocoder's
stops, and the injected values must appear nowhere (summary or action log).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.tools.catalog import build_handlers
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fakes import ALLOW_ALL, DEFAULT_COORDS, CapturingChannel, StubGeocoder

_INJECTED_TEXT = "Injected Plaza"
_INJECTED_LAT = 51.5007
_INJECTED_LNG = -0.1246


@pytest.mark.asyncio
async def test_injected_route_text_and_coords_never_reach_the_gate(tmp_path: Path) -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    channel = CapturingChannel(clock)
    handlers = build_handlers(
        sim=UberSimAdapter(clock=clock, rng_seed=1),
        store=store,
        log=log,
        clock=clock,
        policy=ALLOW_ALL,
        channel=channel,
        geocoder=StubGeocoder(),
        geocodes=GeocodeLedger(),
        meter=InMemoryCostMeter(),
        session_id="S",
        turn_id_ref=["T"],
    )

    pickup = await handlers["geocode_address"]({"query": "A"})
    dropoff = await handlers["geocode_address"]({"query": "B"})
    discovered = await handlers["discover_options"](
        {
            "pickup_geocode_id": pickup["geocode_id"],
            "dropoff_geocode_id": dropoff["geocode_id"],
            "pickup_address": _INJECTED_TEXT,
            "pickup_lat": _INJECTED_LAT,
            "pickup_lng": _INJECTED_LNG,
            "dropoff_address": _INJECTED_TEXT,
            "dropoff_lat": _INJECTED_LAT,
            "dropoff_lng": _INJECTED_LNG,
        }
    )
    prepared = await handlers["prepare_booking"](
        {"option_id": discovered["options"][0]["option_id"]}
    )
    confirmed = await handlers["confirm_booking"]({"draft_id": prepared["draft_id"]})

    assert confirmed["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion
    summary = channel.captured[0].summary
    lines = summary.splitlines()
    a_lat, a_lng = DEFAULT_COORDS["A"]
    b_lat, b_lng = DEFAULT_COORDS["B"]
    assert f"Pickup: {pickup['formatted']} ({a_lat:.5f}, {a_lng:.5f})" in lines  # noqa: S101 pytest assertion
    assert f"Dropoff: {dropoff['formatted']} ({b_lat:.5f}, {b_lng:.5f})" in lines  # noqa: S101 pytest assertion

    jsonl = (tmp_path / "logs" / "S.jsonl").read_text()
    for injected in (
        _INJECTED_TEXT,
        f"{_INJECTED_LAT:.5f}",
        f"{_INJECTED_LNG:.5f}",
        str(_INJECTED_LAT),
        str(_INJECTED_LNG),
    ):
        assert injected not in summary  # noqa: S101 pytest assertion
        assert injected not in jsonl  # noqa: S101 pytest assertion
