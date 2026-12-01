"""discover_options and geocode_address args must not leak raw address strings (invariant 8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog, redact
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.discover import DiscoverArgs, discover_options
from agentic_cab.tools.geocode import GeocodeArgs, geocode_address
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fakes import StubGeocoder

RAW_PICKUP = "742 Evergreen Terrace, Springfield"
RAW_DROPOFF = "31 Spooner Street, Quahog"
RAW_QUERY = "742 Evergreen Terrace, Springfield"


def test_redact_strips_pickup_address_and_dropoff_address_strings() -> None:
    """discover_options no longer takes these keys, but chat history from older
    sessions still holds them, so the key-based redaction stays."""
    raw = {
        "args": {
            "pickup_address": RAW_PICKUP,
            "dropoff_address": RAW_DROPOFF,
            "pickup_lat": 1.0,
            "pickup_lng": 2.0,
            "dropoff_lat": 3.0,
            "dropoff_lng": 4.0,
            "party_size": 1,
        }
    }
    out = redact(raw)
    serialized = json.dumps(out)
    assert RAW_PICKUP not in serialized, "pickup_address leaked"  # noqa: S101 pytest assertion
    assert RAW_DROPOFF not in serialized, "dropoff_address leaked"  # noqa: S101 pytest assertion
    # lat/lng are not PII — they remain.
    assert out["args"]["pickup_lat"] == 1.0  # noqa: S101 pytest assertion
    assert out["args"]["dropoff_lat"] == 3.0  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_discover_log_carries_geocoder_formatted_not_raw(
    tmp_path: Path,
) -> None:
    """Issue criterion 3: after geocode → discover, the log holds no raw address text.

    The discover requested row carries only opaque ids + party_size, and every route
    stop is exactly the geocoder's {formatted, lat, lng}.
    """
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    geocodes = GeocodeLedger()
    geocoder = StubGeocoder(
        coords={RAW_PICKUP: (37.7749, -122.4194), RAW_DROPOFF: (37.7849, -122.4094)}
    )
    ids = [
        (
            await geocode_address(
                GeocodeArgs(query=raw),
                geocoder=geocoder,
                ledger=geocodes,
                log=log,
                clock=clock,
                session_id="S",
                turn_id="T",
            )
        )["geocode_id"]
        for raw in (RAW_PICKUP, RAW_DROPOFF)
    ]
    await discover_options(
        DiscoverArgs(pickup_geocode_id=ids[0], dropoff_geocode_id=ids[1]),
        provider=sim,
        ledger=geocodes,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    contents = (tmp_path / "logs" / "S.jsonl").read_text()
    for raw in (RAW_PICKUP, RAW_DROPOFF):
        assert raw not in contents, "raw address leaked into JSONL log"  # noqa: S101 pytest assertion
        assert quote_plus(raw) not in contents, "URL-encoded address leaked"  # noqa: S101 pytest assertion
        assert quote(raw) not in contents, "URL-encoded address leaked"  # noqa: S101 pytest assertion

    rows = [r for r in log.read("S") if r["tool"] == "discover_options"]
    requested = next(r for r in rows if r["kind"] == "requested")
    assert set(requested["args"]) == {  # noqa: S101 pytest assertion
        "pickup_geocode_id",
        "dropoff_geocode_id",
        "party_size",
    }
    assert requested["args"]["pickup_geocode_id"] == ids[0]  # noqa: S101 pytest assertion
    assert requested["args"]["dropoff_geocode_id"] == ids[1]  # noqa: S101 pytest assertion

    outcome = next(r for r in rows if r["kind"] == "outcome")
    options = outcome["result"]["options"]
    assert options, "discover returned no options"  # noqa: S101 pytest assertion
    for opt in options:
        route = opt["details"]["route"]
        assert route["pickup"] == {  # noqa: S101 pytest assertion
            "formatted": "Geocoded #1, Testville",
            "lat": 37.7749,
            "lng": -122.4194,
        }
        assert route["dropoff"] == {  # noqa: S101 pytest assertion
            "formatted": "Geocoded #2, Testville",
            "lat": 37.7849,
            "lng": -122.4094,
        }


# ---------------------------------------------------------------------------
# geocode_address query redaction (invariant 8 — query is a raw address string)
# ---------------------------------------------------------------------------


class _StubGeocoder:
    async def geocode(self, query: str) -> AddressRef:
        return AddressRef(
            raw=query,
            formatted="742 Evergreen Trc, Springfield, IL 62701, USA",
            lat=39.7817,
            lng=-89.6501,
            confidence=0.95,
            provider_metadata={"alternates": []},
        )


def test_redact_strips_geocode_query_string() -> None:
    raw = {"args": {"query": RAW_QUERY}}
    out = redact(raw)
    serialized = json.dumps(out)
    assert RAW_QUERY not in serialized, "query leaked in redact() output"  # noqa: S101 pytest assertion
    assert out["args"]["query"] == "[redacted-address]"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_geocode_address_log_does_not_contain_raw_query(
    tmp_path: Path,
) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 20, 12, 0, tzinfo=UTC))
    geocoder = _StubGeocoder()
    args = GeocodeArgs(query=RAW_QUERY)

    await geocode_address(
        args,
        geocoder=geocoder,
        ledger=GeocodeLedger(),
        log=log,
        clock=clock,
        session_id="G",
        turn_id="T",
    )

    log_file = tmp_path / "logs" / "G.jsonl"
    contents = log_file.read_text()
    assert RAW_QUERY not in contents, "geocode query leaked into JSONL log"  # noqa: S101 pytest assertion
