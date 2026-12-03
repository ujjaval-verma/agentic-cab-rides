"""Unit tests for prepare_booking tool. Spec §7."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.mock_appointment.provider import MockAppointmentProvider
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.types import AddressRef, AppointmentIntent
from agentic_cab.tools.discover import discover_options
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from tests._fakes import seed_stops


@pytest.mark.asyncio
async def test_prepare_persists_draft_and_emits_2_rows(tmp_path: Path) -> None:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(store=store, clock=clock, rng_seed=1)
    # Run discover to populate option cache
    geocodes = GeocodeLedger()
    d_result = await discover_options(
        seed_stops(geocodes),
        provider=sim,
        ledger=geocodes,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    option_id = d_result["options"][0]["option_id"]
    # Now prepare
    result = await prepare_booking(
        PrepareArgs(option_id=option_id),
        provider=sim,
        store=store,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    assert "draft_id" in result  # noqa: S101 pytest assertion
    assert "fingerprint" in result  # noqa: S101 pytest assertion
    assert store.get_draft(result["draft_id"]) is not None  # noqa: S101 pytest assertion
    rows = log.read("S")
    # Last 2 rows are this tool's requested+outcome
    assert [r["kind"] for r in rows[-2:]] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert rows[-2]["tool"] == "prepare_booking"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_prepare_persists_draft_from_a_provider_without_a_store(tmp_path: Path) -> None:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    provider = MockAppointmentProvider(clock=clock)
    options = await provider.discover(
        AppointmentIntent(
            subject="GP check-up",
            earliest_at=datetime(2026, 5, 20, 9, 0, tzinfo=UTC),
            latest_at=datetime(2026, 5, 20, 17, 0, tzinfo=UTC),
            location=AddressRef(raw="A", formatted="A", lat=37.7, lng=-122.4, confidence=1.0),
        )
    )

    result = await prepare_booking(
        PrepareArgs(option_id=options[0].option_id),
        provider=provider,
        store=store,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=clock,
        session_id="S",
        turn_id="T",
    )

    draft = store.get_draft(result["draft_id"])
    assert draft is not None  # noqa: S101 pytest assertion
    assert draft.option_snapshot == options[0]  # noqa: S101 pytest assertion
