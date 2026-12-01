"""discover_options builds route stops only from the session's geocode ledger."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.types import AddressRef, Intent, Option
from agentic_cab.tools.discover import DiscoverArgs, discover_options
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fakes import seed_stops

_CLOCK = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))


def _sim(tmp_path: Path) -> UberSimAdapter:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    return UberSimAdapter(store=store, clock=_CLOCK, rng_seed=1)


@pytest.mark.asyncio
async def test_discover_emits_requested_and_outcome(tmp_path: Path) -> None:
    ledger = GeocodeLedger()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    result = await discover_options(
        seed_stops(ledger),
        provider=_sim(tmp_path),
        ledger=ledger,
        log=log,
        clock=_CLOCK,
        session_id="S",
        turn_id="T",
    )
    assert "options" in result  # noqa: S101 pytest assertion
    assert len(result["options"]) == 4  # uberx, comfort, uberxl, black (P3 multi-class)  # noqa: S101 pytest assertion
    kinds = [r["kind"] for r in log.read("S")]
    assert kinds == ["requested", "outcome"]  # noqa: S101 pytest assertion


class _SpyProvider:
    """Records the intent discover() receives, delegating to a real sim."""

    def __init__(self, inner: UberSimAdapter) -> None:
        self.intents: list[Intent] = []
        self._inner = inner

    async def discover(self, intent: Intent) -> list[Option]:
        self.intents.append(intent)
        return await self._inner.discover(intent)


@pytest.mark.asyncio
async def test_discover_intent_stops_are_exact_ledger_refs(tmp_path: Path) -> None:
    """Formatted text and coordinates reach RideIntent verbatim from the geocoder."""
    ledger = GeocodeLedger()
    pickup = AddressRef(
        raw="pickup query",
        formatted="Ledger Pickup, 1 Exact Way",
        lat=37.7712345,
        lng=-122.4198765,
        confidence=0.97,
        provider_metadata={"alternates": []},
    )
    dropoff = AddressRef(
        raw="dropoff query",
        formatted="Ledger Dropoff, 9 Precise Ave",
        lat=37.7887654,
        lng=-122.4012345,
        confidence=0.93,
        provider_metadata={"alternates": []},
    )
    spy = _SpyProvider(_sim(tmp_path))

    await discover_options(
        DiscoverArgs(
            pickup_geocode_id=ledger.record(pickup),
            dropoff_geocode_id=ledger.record(dropoff),
            party_size=2,
        ),
        provider=spy,  # type: ignore[arg-type]
        ledger=ledger,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=_CLOCK,
        session_id="S",
        turn_id="T",
    )

    (intent,) = spy.intents
    assert intent.pickup == pickup  # type: ignore[union-attr]  # noqa: S101 pytest assertion
    assert intent.dropoff == dropoff  # type: ignore[union-attr]  # noqa: S101 pytest assertion
    assert intent.party_size == 2  # type: ignore[union-attr]  # noqa: S101 pytest assertion


class _ProviderMustNotBeCalled:
    """BookingProvider stand-in whose discover() fails the test if reached."""

    async def discover(self, intent: object) -> list[object]:
        raise AssertionError("provider.discover must not run for an unknown geocode id")


@pytest.mark.parametrize("unknown_stop", ["pickup", "dropoff"])
@pytest.mark.asyncio
async def test_discover_unknown_geocode_id_errors_with_hint(
    tmp_path: Path, unknown_stop: str
) -> None:
    ledger = GeocodeLedger()
    known = seed_stops(ledger)
    bogus = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    args = known.model_copy(update={f"{unknown_stop}_geocode_id": bogus})
    log = JSONLActionLog(log_dir=tmp_path / "logs")

    result = await discover_options(
        args,
        provider=_ProviderMustNotBeCalled(),  # type: ignore[arg-type]
        ledger=ledger,
        log=log,
        clock=_CLOCK,
        session_id="M",
        turn_id="T",
    )

    assert result["status"] == "error"  # noqa: S101 pytest assertion
    assert result["result"] is None  # noqa: S101 pytest assertion
    assert result["error"] == "UnknownGeocodeId"  # noqa: S101 pytest assertion
    assert "call geocode_address for this stop" in result["hint"]  # noqa: S101 pytest assertion
    assert "geocode_id" in result["hint"]  # noqa: S101 pytest assertion
    rows = log.read("M")
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    outcome = rows[1]
    assert outcome["status"] == "error"  # noqa: S101 pytest assertion
    assert outcome["error"] == "UnknownGeocodeId"  # noqa: S101 pytest assertion
    assert outcome["result"] is None  # noqa: S101 pytest assertion


def test_discover_args_ignore_stray_model_keys() -> None:
    """Model-supplied address text or coordinates are dropped, not carried or rejected."""
    args = DiscoverArgs.model_validate(
        {
            "pickup_geocode_id": "P",
            "dropoff_geocode_id": "D",
            "pickup_address": "Injected Plaza",
            "pickup_lat": 1.0,
            "pickup_lng": 2.0,
        }
    )
    assert args.model_dump() == {  # noqa: S101 pytest assertion
        "pickup_geocode_id": "P",
        "dropoff_geocode_id": "D",
        "party_size": 1,
    }


def _keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        out = set(node)
        for v in node.values():
            out |= _keys(v)
        return out
    if isinstance(node, list):
        return set().union(*(_keys(v) for v in node)) if node else set()
    return set()


@pytest.mark.asyncio
async def test_discover_outcome_route_is_log_safe(tmp_path: Path) -> None:
    """The route in the outcome row is {formatted, lat, lng} only — invariant 8."""
    ledger = GeocodeLedger()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    await discover_options(
        seed_stops(ledger),
        provider=_sim(tmp_path),
        ledger=ledger,
        log=log,
        clock=_CLOCK,
        session_id="S",
        turn_id="T",
    )
    outcome = next(r for r in log.read("S") if r["kind"] == "outcome")
    for opt in outcome["result"]["options"]:
        route = opt["details"]["route"]
        assert set(route["pickup"]) == {"formatted", "lat", "lng"}  # noqa: S101 pytest assertion
        assert set(route["dropoff"]) == {"formatted", "lat", "lng"}  # noqa: S101 pytest assertion
    assert "raw" not in _keys(outcome)  # noqa: S101 pytest assertion
