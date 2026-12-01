"""discover_options and geocode_address args must not leak raw address strings (invariant 8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_plus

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


def _discover_args() -> DiscoverArgs:
    return DiscoverArgs(
        pickup_address=RAW_PICKUP,
        pickup_lat=37.7749,
        pickup_lng=-122.4194,
        dropoff_address=RAW_DROPOFF,
        dropoff_lat=37.7849,
        dropoff_lng=-122.4094,
    )


@pytest.mark.asyncio
async def test_discover_log_carries_geocoder_formatted_not_raw(
    tmp_path: Path,
) -> None:
    """Criterion 1: route stops carry geocoder text + lat/lng; the raw address never lands."""
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    await discover_options(
        _discover_args(),
        provider=sim,
        geocoder=StubGeocoder(
            coords={RAW_PICKUP: (37.7749, -122.4194), RAW_DROPOFF: (37.7849, -122.4094)}
        ),
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    contents = (tmp_path / "logs" / "S.jsonl").read_text()
    assert RAW_PICKUP not in contents, "pickup_address leaked into JSONL log"  # noqa: S101 pytest assertion
    assert RAW_DROPOFF not in contents, "dropoff_address leaked into JSONL log"  # noqa: S101 pytest assertion

    rows = log.read("S")
    requested = next(r for r in rows if r["kind"] == "requested")
    assert requested["args"]["pickup_address"] == "[redacted-address]"  # noqa: S101 pytest assertion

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


class _ProviderMustNotBeCalled:
    """BookingProvider stand-in whose discover() fails the test if reached."""

    async def discover(self, intent: object) -> list[object]:
        raise AssertionError("provider.discover must not run after a geocoder failure")


@pytest.mark.asyncio
async def test_discover_geocoder_error_logs_type_only(tmp_path: Path) -> None:
    """A geocoder exception message may echo the raw query; only its type is logged."""
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    leaky = RuntimeError(f"HTTP 503 for url ...?q={quote_plus(RAW_PICKUP)} ({RAW_PICKUP})")

    result = await discover_options(
        _discover_args(),
        provider=_ProviderMustNotBeCalled(),  # type: ignore[arg-type]
        geocoder=StubGeocoder(error=leaky),
        log=log,
        clock=clock,
        session_id="E",
        turn_id="T",
    )

    contents = (tmp_path / "logs" / "E.jsonl").read_text()
    assert RAW_PICKUP not in contents  # noqa: S101 pytest assertion
    assert quote_plus(RAW_PICKUP) not in contents  # noqa: S101 pytest assertion
    outcome = next(r for r in log.read("E") if r["kind"] == "outcome")
    assert outcome["status"] == "error"  # noqa: S101 pytest assertion
    assert outcome["error"] == "RuntimeError"  # noqa: S101 pytest assertion
    assert result["error"] == "RuntimeError"  # noqa: S101 pytest assertion
    assert RAW_PICKUP not in json.dumps(result)  # noqa: S101 pytest assertion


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
