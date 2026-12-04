import json
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.core.types import (
    Booking,
    BookingEvent,
    BookingStatus,
    Draft,
    Money,
    Option,
    RideOptionDetails,
)


def _opt() -> Option:
    return Option(
        option_id="opt-1",
        provider="uber-sim",
        title="UberX",
        price=Money(amount_cents=1500, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(vehicle_class="uberx", capacity=4),
        expires_at=datetime(2026, 5, 19, 13, 0, tzinfo=UTC),
    )


def _draft(draft_id: str = "D1", expires_in_seconds: int = 60) -> Draft:
    return Draft(
        draft_id=draft_id,
        option_snapshot=_opt(),
        fingerprint="f" * 64,
        created_at=datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
        expires_at=datetime(2026, 5, 19, 12, 0, tzinfo=UTC) + timedelta(seconds=expires_in_seconds),
    )


def _booking(booking_id: str = "B1") -> Booking:
    return Booking(
        booking_id=booking_id,
        draft_id="D1",
        status=BookingStatus.REQUESTED,
        provider="uber-sim",
        summary=_opt(),
    )


@pytest.fixture
def store(tmp_path: Path) -> SqliteStateStore:
    s = SqliteStateStore(db_path=tmp_path / "state.db")
    s.apply_schema()
    return s


def test_put_and_get_draft(store: SqliteStateStore) -> None:
    d = _draft()
    store.put_draft(d)
    got = store.get_draft("D1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.draft_id == "D1"  # noqa: S101 pytest assertion
    assert got.option_snapshot.price.amount_cents == 1500  # noqa: S101 pytest assertion


def test_consume_draft_is_atomic_single_use(store: SqliteStateStore) -> None:
    store.put_draft(_draft())
    now = datetime(2026, 5, 19, 12, 0, 30, tzinfo=UTC)
    assert store.consume_draft("D1", at=now) is True  # noqa: S101 pytest assertion
    assert store.consume_draft("D1", at=now) is False  # noqa: S101 pytest assertion


def test_claim_or_recall_new_then_recalled(store: SqliteStateStore) -> None:
    # set up a booking row first (FK)
    store.put_draft(_draft())
    booking = _booking()
    store.put_booking(booking)
    key = "K1"
    first = store.claim_or_recall(key, scope="confirm")
    assert first.status == "new"  # noqa: S101 pytest assertion
    assert first.booking_id is None  # noqa: S101 pytest assertion
    store.finalize_idempotency(key, booking=booking)
    second = store.claim_or_recall(key, scope="confirm")
    assert second.status == "recalled"  # noqa: S101 pytest assertion
    assert second.booking_id == "B1"  # noqa: S101 pytest assertion


def test_claim_or_recall_in_progress_returns_in_progress(store: SqliteStateStore) -> None:
    """Claimed but never finalised → on re-call with same key, return status='in_progress'.

    P3 restart-survival semantic (T30): a claimed-but-not-finalised row signals
    that a prior call is in-flight (or crashed). The caller must NOT re-issue a
    provider call; instead it surfaces 'in_progress' to the agent.
    """
    key = "K-CRASH"
    first = store.claim_or_recall(key, scope="confirm")
    assert first.status == "new"  # noqa: S101 pytest assertion
    # simulate crash: no finalize_idempotency call
    second = store.claim_or_recall(key, scope="confirm")
    assert second.status == "in_progress"  # noqa: S101 pytest assertion
    assert second.booking_id is None  # noqa: S101 pytest assertion


@pytest.mark.parametrize("thread_mode", ["same_thread", "shared_with_write_lock"])
def test_close_closes_the_connection_and_is_idempotent(tmp_path: Path, thread_mode: str) -> None:
    s = SqliteStateStore(
        db_path=tmp_path / "state.db", check_same_thread=thread_mode == "same_thread"
    )
    s.apply_schema()

    s.close()

    with pytest.raises(sqlite3.ProgrammingError):
        s.list_pending_confirmations(now=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    s.close()  # second close is a no-op


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [
        ("confirmed", BookingStatus.REQUESTED),
        ("driver_assigned", BookingStatus.MATCHED),
        ("en_route", BookingStatus.DRIVER_ARRIVING),
        ("arrived", BookingStatus.DRIVER_ARRIVING),
    ],
)
def test_get_booking_maps_legacy_status_words(
    store: SqliteStateStore, legacy: str, expected: BookingStatus
) -> None:
    """Rows written before the single vocabulary stay loadable."""
    store.put_draft(_draft())
    store.put_booking(_booking())
    store._conn.execute("UPDATE bookings SET status = ? WHERE booking_id = ?", (legacy, "B1"))
    store._conn.commit()
    got = store.get_booking("B1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.status is expected  # noqa: S101 pytest assertion


def _event_rows(store: SqliteStateStore, booking_id: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(store.db_path)
    try:
        return conn.execute(
            "SELECT ts, kind, payload FROM booking_events WHERE booking_id = ? ORDER BY id",
            (booking_id,),
        ).fetchall()
    finally:
        conn.close()


_EVENT_TS = datetime(2026, 5, 19, 12, 1, 30, tzinfo=UTC)


def _status_event() -> BookingEvent:
    return BookingEvent(
        ts=_EVENT_TS, kind="status_changed", payload={"from": "requested", "to": "matched"}
    )


def test_update_booking_status_cas_applies_and_appends_event(store: SqliteStateStore) -> None:
    store.put_draft(_draft())
    store.put_booking(_booking())

    applied = store.update_booking_status(
        "B1", BookingStatus.MATCHED, _status_event(), expected_status=BookingStatus.REQUESTED
    )

    assert applied is True  # noqa: S101 pytest assertion
    got = store.get_booking("B1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.status is BookingStatus.MATCHED  # noqa: S101 pytest assertion
    rows = _event_rows(store, "B1")
    assert len(rows) == 1  # noqa: S101 pytest assertion
    ts, kind, payload = rows[0]
    assert ts == _EVENT_TS.isoformat()  # noqa: S101 pytest assertion
    assert kind == "status_changed"  # noqa: S101 pytest assertion
    assert json.loads(payload) == {"from": "requested", "to": "matched"}  # noqa: S101 pytest assertion


def test_update_booking_status_cas_loses_race_to_cancel(store: SqliteStateStore) -> None:
    """A track that read `requested` must not overwrite a concurrent cancel."""
    store.put_draft(_draft())
    store.put_booking(_booking())
    store.put_booking(_booking().model_copy(update={"status": BookingStatus.CANCELLED}))

    applied = store.update_booking_status(
        "B1", BookingStatus.MATCHED, _status_event(), expected_status=BookingStatus.REQUESTED
    )

    assert applied is False  # noqa: S101 pytest assertion
    got = store.get_booking("B1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.status is BookingStatus.CANCELLED  # noqa: S101 pytest assertion
    assert _event_rows(store, "B1") == []  # noqa: S101 pytest assertion


def test_update_booking_status_cas_matches_legacy_alias(store: SqliteStateStore) -> None:
    """A raw legacy `en_route` row reads as driver_arriving, so the CAS must match it."""
    store.put_draft(_draft())
    store.put_booking(_booking())
    store._conn.execute("UPDATE bookings SET status = 'en_route' WHERE booking_id = 'B1'")
    store._conn.commit()

    applied = store.update_booking_status(
        "B1",
        BookingStatus.IN_PROGRESS,
        _status_event(),
        expected_status=BookingStatus.DRIVER_ARRIVING,
    )

    assert applied is True  # noqa: S101 pytest assertion
    got = store.get_booking("B1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.status is BookingStatus.IN_PROGRESS  # noqa: S101 pytest assertion
    assert len(_event_rows(store, "B1")) == 1  # noqa: S101 pytest assertion


def test_update_booking_status_without_expected_is_unconditional(store: SqliteStateStore) -> None:
    store.put_draft(_draft())
    store.put_booking(_booking().model_copy(update={"status": BookingStatus.CANCELLED}))

    applied = store.update_booking_status("B1", BookingStatus.MATCHED, _status_event())

    assert applied is True  # noqa: S101 pytest assertion
    got = store.get_booking("B1")
    assert got is not None  # noqa: S101 pytest assertion
    assert got.status is BookingStatus.MATCHED  # noqa: S101 pytest assertion
    assert len(_event_rows(store, "B1")) == 1  # noqa: S101 pytest assertion


def test_booked_cents_since_sums_the_days_standing_bookings(store: SqliteStateStore) -> None:
    # Far from the real date, so a sum dated by the wall clock would fail.
    midnight = datetime(2031, 3, 2, tzinfo=UTC)
    this_morning = midnight + timedelta(hours=9)
    yesterday = midnight - timedelta(seconds=1)
    # 01:00 at UTC+2 is still yesterday in UTC, though its text sorts after midnight.
    yesterday_elsewhere = datetime(2031, 3, 2, 1, tzinfo=timezone(timedelta(hours=2)))

    def book(
        cents: int,
        *,
        prepared: datetime = this_morning,
        consumed: datetime | None = this_morning,
        status: BookingStatus = BookingStatus.REQUESTED,
        currency: str = "USD",
    ) -> None:
        option = _opt().model_copy(update={"price": Money(amount_cents=cents, currency=currency)})
        draft_id = f"D{cents}"
        store.put_draft(_draft(draft_id).model_copy(update={"created_at": prepared}))
        store.put_booking(
            Booking(
                booking_id=f"B{cents}",
                draft_id=draft_id,
                status=status,
                provider="uber-sim",
                summary=option,
            )
        )
        if consumed is not None:
            store.consume_draft(draft_id, at=consumed)

    assert store.booked_cents_since(midnight, "USD") == 0  # noqa: S101 pytest assertion

    book(1)
    book(2, status=BookingStatus.COMPLETED)
    book(4, prepared=yesterday, consumed=midnight)
    book(8, consumed=None)  # confirm failed before consuming the draft
    book(16, status=BookingStatus.CANCELLED)
    book(32, status=BookingStatus.FAILED)
    book(64, prepared=yesterday, consumed=yesterday)
    book(128, prepared=yesterday, consumed=None)
    book(256, consumed=yesterday_elsewhere)
    book(512, currency="EUR")

    assert store.booked_cents_since(midnight, "USD") == 1 + 2 + 4 + 8  # noqa: S101 pytest assertion


def test_schema_apply_is_idempotent(store: SqliteStateStore) -> None:
    store.apply_schema()
    store.apply_schema()  # second apply must not raise


def test_get_draft_consumed_at_returns_none_until_consumed(store: SqliteStateStore) -> None:
    store.put_draft(_draft())
    result = store.get_draft_consumed_at("D1")
    assert result is None  # noqa: S101 pytest assertion


def test_get_draft_consumed_at_returns_timestamp_after_consume(store: SqliteStateStore) -> None:
    store.put_draft(_draft())
    consumed_time = datetime(2026, 5, 19, 12, 1, 0, tzinfo=UTC)
    store.consume_draft("D1", at=consumed_time)
    result = store.get_draft_consumed_at("D1")
    assert result is not None  # noqa: S101 pytest assertion
    assert result == consumed_time  # noqa: S101 pytest assertion


def test_get_draft_consumed_at_returns_utc_aware_even_for_naive_stored_value(
    store: SqliteStateStore,
) -> None:
    """A naive ISO string in the DB (no UTC offset) must still yield a UTC-aware datetime."""
    store.put_draft(_draft())
    # Directly insert a naive ISO string to simulate a pre-fix or foreign-written row.
    store._conn.execute(
        "UPDATE drafts SET consumed_at = ? WHERE draft_id = ?",
        ("2026-05-19T12:01:00", "D1"),
    )
    store._conn.commit()
    result = store.get_draft_consumed_at("D1")
    assert result is not None  # noqa: S101 pytest assertion
    assert result.tzinfo is not None  # noqa: S101 pytest assertion
    assert result.tzinfo == UTC  # noqa: S101 pytest assertion
    assert result == datetime(2026, 5, 19, 12, 1, 0, tzinfo=UTC)  # noqa: S101 pytest assertion
