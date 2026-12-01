from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.tools.discover import DiscoverArgs, discover_options
from tests._fakes import StubGeocoder


@pytest.mark.asyncio
async def test_discover_emits_requested_and_outcome(tmp_path: Path) -> None:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    args = DiscoverArgs(
        pickup_address="A",
        pickup_lat=37.7749,
        pickup_lng=-122.4194,
        dropoff_address="B",
        dropoff_lat=37.7849,
        dropoff_lng=-122.4094,
    )
    result = await discover_options(
        args,
        provider=sim,
        geocoder=StubGeocoder(),
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    assert "options" in result  # noqa: S101 pytest assertion
    assert len(result["options"]) == 4  # uberx, comfort, uberxl, black (P3 multi-class)  # noqa: S101 pytest assertion
    rows = log.read("S")
    kinds = [r["kind"] for r in rows]
    assert kinds == ["requested", "outcome"]  # noqa: S101 pytest assertion


class _ProviderMustNotBeCalled:
    """BookingProvider stand-in whose discover() fails the test if reached."""

    async def discover(self, intent: object) -> list[object]:
        raise AssertionError("provider.discover must not run on a geocode mismatch")


@pytest.mark.asyncio
async def test_discover_rejects_coords_that_disagree_with_geocoded_text(
    tmp_path: Path,
) -> None:
    """Summary text and priced coordinates must name the same place.

    The model's pickup text "A" geocodes near (37.7749, -122.4194), but the model
    passed coordinates ~4 km away. Pricing those would show the user one place and
    book another, so discover errors without reaching the provider.
    """
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    args = DiscoverArgs(
        pickup_address="A",
        pickup_lat=37.8100,
        pickup_lng=-122.4194,
        dropoff_address="B",
        dropoff_lat=37.7849,
        dropoff_lng=-122.4094,
    )
    result = await discover_options(
        args,
        provider=_ProviderMustNotBeCalled(),  # type: ignore[arg-type]
        geocoder=StubGeocoder(),
        log=log,
        clock=clock,
        session_id="M",
        turn_id="T",
    )
    assert result == {"status": "error", "result": None, "error": "GeocodeMismatchError"}  # noqa: S101 pytest assertion
    rows = log.read("M")
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == "GeocodeMismatchError"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_discover_accepts_coords_within_tolerance(tmp_path: Path) -> None:
    """A small offset (~50 m) between geocode and supplied coordinates is not a mismatch."""
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    args = DiscoverArgs(
        pickup_address="A",
        pickup_lat=37.7753,
        pickup_lng=-122.4194,
        dropoff_address="B",
        dropoff_lat=37.7849,
        dropoff_lng=-122.4094,
    )
    result = await discover_options(
        args,
        provider=sim,
        geocoder=StubGeocoder(),
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    assert "options" in result  # noqa: S101 pytest assertion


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
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    args = DiscoverArgs(
        pickup_address="A",
        pickup_lat=37.7749,
        pickup_lng=-122.4194,
        dropoff_address="B",
        dropoff_lat=37.7849,
        dropoff_lng=-122.4094,
    )
    await discover_options(
        args,
        provider=sim,
        geocoder=StubGeocoder(),
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    outcome = next(r for r in log.read("S") if r["kind"] == "outcome")
    for opt in outcome["result"]["options"]:
        route = opt["details"]["route"]
        assert set(route["pickup"]) == {"formatted", "lat", "lng"}  # noqa: S101 pytest assertion
        assert set(route["dropoff"]) == {"formatted", "lat", "lng"}  # noqa: S101 pytest assertion
    assert "raw" not in _keys(outcome)  # noqa: S101 pytest assertion
