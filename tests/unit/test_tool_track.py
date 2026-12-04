"""Unit tests for tools/track.py — non-gated; emits requested + outcome only, and records a
status change the provider reports (compare-and-set + one booking_events row)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.core.types import (
    Booking,
    BookingStatus,
    CancelQuote,
    Draft,
    Intent,
    Money,
    NotCancellable,
    Option,
    RideOptionDetails,
)
from agentic_cab.tools.track import TrackArgs, track_booking

# ---------------------------------------------------------------------------
# Stub BookingProvider — DI only, no real adapter in unit tests
# Implements the full protocol so pyright is satisfied.
# ---------------------------------------------------------------------------


class _StubProvider:
    name: str = "stub"
    supported_intent_kinds: ClassVar[set[str]] = {"ride"}

    def __init__(self, result: Booking | Exception) -> None:
        self._result = result
        self.tracked: list[Booking] = []

    async def discover(self, intent: Intent) -> list[Option]:
        return []

    async def prepare(self, option_id: str) -> Draft:
        raise NotImplementedError

    async def confirm(self, draft: Draft, idempotency_key: str) -> Booking:
        raise NotImplementedError

    async def track(self, booking: Booking) -> Booking:
        self.tracked.append(booking)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result

    async def cancel(self, booking: Booking, idempotency_key: str) -> Booking:
        raise NotImplementedError

    async def quote_cancel_fee(self, booking: Booking) -> CancelQuote | NotCancellable:
        raise NotImplementedError


_EXPIRES = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
_FROZEN_CLOCK = FrozenClock(start=datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC))


def _make_booking(booking_id: str = "BID-001") -> Booking:
    return Booking(
        booking_id=booking_id,
        draft_id="DRAFT-001",
        status=BookingStatus.DRIVER_ARRIVING,
        provider="uber_sim",
        summary=Option(
            option_id="OPT-001",
            provider="uber_sim",
            title="UberX",
            price=Money(amount_cents=1850, currency="USD"),
            eta_seconds=300,
            when=None,
            details=RideOptionDetails(vehicle_class="uberx", capacity=4),
            expires_at=_EXPIRES,
        ),
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_returns_booking_dict(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    booking = _make_booking("BID-001")
    provider = _StubProvider(booking)
    args = TrackArgs(booking_id="BID-001")

    result = await track_booking(
        args,
        provider=provider,
        store=_real_store(tmp_path, BookingStatus.DRIVER_ARRIVING),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S1",
        turn_id="T1",
    )

    expected = {
        "booking_id": "BID-001",
        "status": "driver_arriving",
        "summary_title": "UberX",
        "price_cents": 1850,
    }
    assert result == expected  # noqa: S101 pytest assertion

    rows = log.read("S1")
    outcome = rows[1]
    assert outcome["kind"] == "outcome"  # noqa: S101 pytest assertion
    assert outcome["status"] == "ok"  # noqa: S101 pytest assertion
    assert outcome["result"] == expected  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_emits_requested_then_outcome_only(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(_make_booking("BID-002"))
    args = TrackArgs(booking_id="BID-002")

    await track_booking(
        args,
        provider=provider,
        store=_real_store(tmp_path, BookingStatus.DRIVER_ARRIVING, "BID-002"),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S2",
        turn_id="T2",
    )

    rows = log.read("S2")
    assert len(rows) == 2, f"Expected exactly 2 rows, got {len(rows)}: {rows}"  # noqa: S101 pytest assertion

    requested, outcome = rows
    assert requested["kind"] == "requested"  # noqa: S101 pytest assertion
    assert outcome["kind"] == "outcome"  # noqa: S101 pytest assertion
    assert requested["action_id"] == outcome["action_id"]  # noqa: S101 pytest assertion

    kinds = {r["kind"] for r in rows}
    assert "verified" not in kinds  # noqa: S101 pytest assertion
    assert "executed" not in kinds  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_runner_kwargs_with_clock_no_type_error(tmp_path: Path) -> None:
    """Regression: runner._track passes (provider, log, clock, session_id, turn_id).

    Clock is now a required param (invariant 9). Verify the full call-site signature
    compiles and executes without TypeError.
    """
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    booking = _make_booking("BID-REG")
    provider = _StubProvider(booking)

    # Replicate the exact kwargs the runner threads (with clock)
    result = await track_booking(
        TrackArgs(booking_id="BID-REG"),
        provider=provider,
        store=_real_store(tmp_path, BookingStatus.DRIVER_ARRIVING, "BID-REG"),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S-REG",
        turn_id="T-REG",
    )

    assert result["booking_id"] == "BID-REG"  # noqa: S101 pytest assertion
    assert result["status"] == "driver_arriving"  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# Persistence: track writes the provider's status through the StateStore port
# ---------------------------------------------------------------------------


def _real_store(
    tmp_path: Path, status: BookingStatus | None, booking_id: str = "BID-001"
) -> SqliteStateStore:
    """A real store holding `booking_id` at `status` (or no booking at all when None)."""
    store = SqliteStateStore(db_path=tmp_path / "state.db")
    store.apply_schema()
    if status is not None:
        booking = _make_booking(booking_id)
        store.put_draft(
            Draft(
                draft_id=booking.draft_id,
                option_snapshot=booking.summary,
                fingerprint="f" * 64,
                created_at=_FROZEN_CLOCK.now(),
                expires_at=_FROZEN_CLOCK.now(),
            )
        )
        store.put_booking(booking.model_copy(update={"status": status}))
    return store


def _events(store: SqliteStateStore) -> list[tuple[str, str, dict[str, object]]]:
    conn = sqlite3.connect(store.db_path)
    try:
        rows = conn.execute(
            "SELECT ts, kind, payload FROM booking_events WHERE booking_id = 'BID-001' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return [(ts, kind, json.loads(payload)) for ts, kind, payload in rows]


async def _track(store: SqliteStateStore, provider: _StubProvider, log: JSONLActionLog) -> Any:
    return await track_booking(
        TrackArgs(booking_id="BID-001"),
        provider=provider,
        store=store,
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S-P",
        turn_id="T-P",
    )


@pytest.mark.asyncio
async def test_track_persists_status_change_and_appends_event(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.REQUESTED)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(_make_booking("BID-001"))  # provider reports driver_arriving

    result = await _track(store, provider, log)

    assert result["status"] == "driver_arriving"  # noqa: S101 pytest assertion
    stored = store.get_booking("BID-001")
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.DRIVER_ARRIVING  # noqa: S101 pytest assertion
    assert _events(store) == [  # noqa: S101 pytest assertion
        (
            _FROZEN_CLOCK.now().isoformat(),
            "status_changed",
            {"from": "requested", "to": "driver_arriving"},
        )
    ]
    assert [r["kind"] for r in log.read("S-P")] == ["requested", "outcome"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_without_change_writes_no_event(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.DRIVER_ARRIVING)
    log = JSONLActionLog(log_dir=tmp_path / "logs")

    await _track(store, _StubProvider(_make_booking("BID-001")), log)

    assert _events(store) == []  # noqa: S101 pytest assertion
    assert [r["kind"] for r in log.read("S-P")] == ["requested", "outcome"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_second_track_without_change_keeps_one_event(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.REQUESTED)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(_make_booking("BID-001"))

    await _track(store, provider, log)
    await _track(store, provider, log)

    assert len(_events(store)) == 1  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_backward_status_writes_nothing(tmp_path: Path) -> None:
    """A provider status earlier than the stored one (e.g. a sim rebuilt after a restart
    reporting `requested`) must not regress the booking or log a false history."""
    store = _real_store(tmp_path, BookingStatus.IN_PROGRESS)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(
        _make_booking("BID-001").model_copy(update={"status": BookingStatus.REQUESTED})
    )

    await _track(store, provider, log)

    stored = store.get_booking("BID-001")
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.IN_PROGRESS  # noqa: S101 pytest assertion
    assert _events(store) == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_terminal_to_other_terminal_writes_nothing(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.CANCELLED)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(
        _make_booking("BID-001").model_copy(update={"status": BookingStatus.COMPLETED})
    )

    await _track(store, provider, log)

    stored = store.get_booking("BID-001")
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.CANCELLED  # noqa: S101 pytest assertion
    assert _events(store) == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_provider_error_leaves_store_untouched(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.REQUESTED)
    log = JSONLActionLog(log_dir=tmp_path / "logs")

    result = await _track(store, _StubProvider(ValueError("no driver near 12 Elm St")), log)

    assert result == {"status": "error", "error": "ValueError"}  # noqa: S101 pytest assertion
    rows = log.read("S-P")
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == "ValueError"  # noqa: S101 pytest assertion
    log_text = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl"))
    assert "S-P" in "".join(p.name for p in (tmp_path / "logs").glob("*.jsonl"))  # noqa: S101 pytest assertion
    assert "12 Elm St" not in log_text  # noqa: S101 pytest assertion
    stored = store.get_booking("BID-001")
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.REQUESTED  # noqa: S101 pytest assertion
    assert _events(store) == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_passes_the_stored_booking_to_the_provider(tmp_path: Path) -> None:
    store = _real_store(tmp_path, BookingStatus.REQUESTED)
    stored = store.get_booking("BID-001")
    provider = _StubProvider(_make_booking("BID-001"))

    await _track(store, provider, JSONLActionLog(log_dir=tmp_path / "logs"))

    assert provider.tracked == [stored]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_booking_absent_from_store_errors_without_calling_provider(
    tmp_path: Path,
) -> None:
    store = _real_store(tmp_path, None)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(_make_booking("BID-001"))

    result = await _track(store, provider, log)

    assert result == {"status": "error", "error": "unknown booking: BID-001"}  # noqa: S101 pytest assertion
    assert [r["kind"] for r in log.read("S-P")] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert provider.tracked == []  # noqa: S101 pytest assertion
    assert store.get_booking("BID-001") is None  # noqa: S101 pytest assertion
    assert _events(store) == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_unknown_booking_returns_error_dict_no_raise(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    provider = _StubProvider(ValueError("unknown booking"))
    args = TrackArgs(booking_id="BID-MISSING")

    result = await track_booking(
        args,
        provider=provider,
        store=_real_store(tmp_path, None),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S3",
        turn_id="T3",
    )

    assert result == {"status": "error", "error": "unknown booking: BID-MISSING"}  # noqa: S101 pytest assertion

    rows = log.read("S3")
    assert len(rows) == 2  # noqa: S101 pytest assertion
    requested, outcome = rows
    assert requested["kind"] == "requested"  # noqa: S101 pytest assertion
    assert outcome["kind"] == "outcome"  # noqa: S101 pytest assertion
    assert outcome["status"] == "error"  # noqa: S101 pytest assertion
    assert outcome["error"] == "unknown booking: BID-MISSING"  # noqa: S101 pytest assertion
    assert outcome["result"] is None  # noqa: S101 pytest assertion
