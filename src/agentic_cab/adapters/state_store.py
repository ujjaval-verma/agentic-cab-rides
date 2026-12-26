"""SqliteStateStore — see spec §10a + CLAUDE.md inv. 5, 7, 11."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

import structlog
from pydantic import ValidationError

from agentic_cab.core.ports import ClaimResult, ConfirmationRequest, PendingConfirmationRecord
from agentic_cab.core.types import (
    AppointmentIntent,
    Booking,
    BookingEvent,
    BookingStatus,
    Draft,
    Intent,
    Option,
    RideIntent,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_log = structlog.get_logger(__name__)

# Status words written before the single BookingStatus vocabulary; mapped on read so
# existing `data/state.db` rows stay loadable. Nothing writes these words any more.
_LEGACY_STATUS: dict[str, BookingStatus] = {
    "confirmed": BookingStatus.REQUESTED,
    "driver_assigned": BookingStatus.MATCHED,
    "en_route": BookingStatus.DRIVER_ARRIVING,
    "arrived": BookingStatus.DRIVER_ARRIVING,
}


class SqliteStateStore:
    """SQLite-backed state store.

    Args:
        db_path: Path to the SQLite file. Parent directories are created on demand.
        check_same_thread: Passed directly to ``sqlite3.connect``. Set to ``False``
            for the FastAPI web path, which runs handlers on different asyncio
            threads. When ``False``, a ``threading.Lock`` serialises every write so
            concurrent writes do not corrupt the database. Read operations on SQLite
            are safe without locking because WAL mode allows concurrent readers.
    """

    def __init__(self: Self, db_path: Path, *, check_same_thread: bool = True) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=check_same_thread)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        # Serialise writes across threads when check_same_thread=False.
        self._write_lock: threading.Lock | None = None if check_same_thread else threading.Lock()

    @contextlib.contextmanager
    def _write(self: Self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager that acquires the write lock (if set) and commits the transaction."""
        if self._write_lock is not None:
            with self._write_lock, self._conn:
                yield self._conn
        else:
            with self._conn:
                yield self._conn

    def close(self: Self) -> None:
        """Close the connection (under the write lock when present); a second call is a no-op.

        Lifecycle only, so not part of the `StateStore` port: the owner that built
        the store (e.g. the web app's lifespan) closes it on shutdown.
        """
        if self._write_lock is not None:
            with self._write_lock:
                self._conn.close()
        else:
            self._conn.close()

    @property
    def db_path(self: Self) -> Path:
        """Read-only path to the underlying SQLite database file."""
        return self._db_path

    def apply_schema(self: Self) -> None:
        sql = _SCHEMA_PATH.read_text()
        with self._write() as conn:
            conn.executescript(sql)

    # --- Drafts ---

    def put_draft(self: Self, draft: Draft) -> None:
        intent_json: str | None = None
        if draft.intent_snapshot is not None:
            intent_json = draft.intent_snapshot.model_dump_json()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO drafts"
                "(draft_id, option_snapshot, fingerprint, created_at, expires_at, intent_snapshot)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    draft.draft_id,
                    draft.option_snapshot.model_dump_json(),
                    draft.fingerprint,
                    draft.created_at.isoformat(),
                    draft.expires_at.isoformat(),
                    intent_json,
                ),
            )

    def get_draft(self: Self, draft_id: str) -> Draft | None:
        row = self._conn.execute(
            "SELECT draft_id, option_snapshot, fingerprint, created_at, expires_at, intent_snapshot"
            " FROM drafts WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        if row is None:
            return None
        opt = Option.model_validate_json(row[1])
        intent: Intent | None = None
        if row[5] is not None:
            raw_intent = json.loads(row[5])
            kind = raw_intent.get("kind", "ride")
            if kind == "appointment":
                intent = AppointmentIntent.model_validate(raw_intent)
            else:
                intent = RideIntent.model_validate(raw_intent)
        return Draft(
            draft_id=row[0],
            option_snapshot=opt,
            fingerprint=row[2],
            created_at=datetime.fromisoformat(row[3]),
            expires_at=datetime.fromisoformat(row[4]),
            intent_snapshot=intent,
        )

    def consume_draft(self: Self, draft_id: str, at: datetime) -> bool:
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE drafts SET consumed_at = ? WHERE draft_id = ? AND consumed_at IS NULL",
                (at.isoformat(), draft_id),
            )
            return cur.rowcount == 1

    def get_draft_consumed_at(self: Self, draft_id: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT consumed_at FROM drafts WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        dt = datetime.fromisoformat(row[0])
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)

    # --- Bookings ---

    def put_booking(self: Self, booking: Booking) -> None:
        now = datetime.now(UTC)
        # Active bookings are ordered by the timestamp text, so keep it in UTC.
        created_at = (booking.created_at or now).astimezone(UTC)
        with self._write() as conn:
            conn.execute(
                """INSERT INTO bookings(booking_id, draft_id, provider, status, summary,
                                        created_at, updated_at, cancelled_at, cancellation)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(booking_id) DO UPDATE SET
                       status = excluded.status,
                       summary = excluded.summary,
                       updated_at = excluded.updated_at""",
                (
                    booking.booking_id,
                    booking.draft_id,
                    booking.provider,
                    booking.status.value,
                    booking.summary.model_dump_json(),
                    created_at.isoformat(),
                    now.isoformat(),
                    None,
                    None,
                ),
            )

    def get_booking(self: Self, booking_id: str) -> Booking | None:
        row = self._conn.execute(
            "SELECT booking_id, draft_id, provider, status, summary, created_at"
            " FROM bookings WHERE booking_id = ?",
            (booking_id,),
        ).fetchone()
        if row is None:
            return None
        raw_status: str = row[3]
        status = _LEGACY_STATUS.get(raw_status)
        return Booking(
            booking_id=row[0],
            draft_id=row[1],
            provider=row[2],
            status=status if status is not None else BookingStatus(raw_status),
            summary=Option.model_validate_json(row[4]),
            created_at=datetime.fromisoformat(row[5]),
        )

    def update_booking_status(
        self: Self,
        booking_id: str,
        status: BookingStatus,
        event: BookingEvent,
        *,
        expected_status: BookingStatus | None = None,
    ) -> bool:
        """Set the status and append ``event``, in one transaction.

        With ``expected_status`` this is a compare-and-set: the row changes only if its
        stored status still equals ``expected_status`` (a track that lost a race to a
        cancel must not resurrect the booking). The event row is written only when the
        status row changed. Returns whether it did. A legacy row whose word maps to
        ``expected_status`` on read (see ``_LEGACY_STATUS``) matches too.
        """
        sql = "UPDATE bookings SET status = ?, updated_at = ? WHERE booking_id = ?"
        params: tuple[str, ...] = (status.value, event.ts.isoformat(), booking_id)
        if expected_status is not None:
            accepted = (
                expected_status.value,
                *(word for word, mapped in _LEGACY_STATUS.items() if mapped is expected_status),
            )
            sql += f" AND status IN ({', '.join('?' * len(accepted))})"
            params = (*params, *accepted)
        with self._write() as conn:
            cur = conn.execute(sql, params)
            if cur.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO booking_events(booking_id, ts, kind, payload) VALUES (?, ?, ?, ?)",
                (
                    booking_id,
                    event.ts.isoformat(),
                    event.kind,
                    json.dumps(event.payload, default=str),
                ),
            )
        return True

    def list_active_bookings(self: Self) -> list[Booking]:
        rows = self._conn.execute(
            "SELECT booking_id FROM bookings"
            " WHERE status NOT IN ('completed','cancelled','failed')",
        ).fetchall()
        out: list[Booking] = []
        for (booking_id,) in rows:
            b = self.get_booking(booking_id)
            if b is not None:
                out.append(b)
        return out

    def booked_cents_since(self: Self, since: datetime, currency: str) -> int:
        # Drafts always use the injected clock. Some bookings use wall time.
        # SQLite's datetime() converts both sides to UTC.
        row = self._conn.execute(
            "SELECT COALESCE(SUM(json_extract(b.summary, '$.price.amount_cents')), 0)"
            " FROM bookings b JOIN drafts d ON d.draft_id = b.draft_id"
            " WHERE b.status NOT IN ('cancelled','failed')"
            "   AND json_extract(b.summary, '$.price.currency') = ?"
            "   AND datetime(COALESCE(d.consumed_at, d.created_at)) >= datetime(?)",
            (currency, since.isoformat()),
        ).fetchone()
        return int(row[0])

    # --- Idempotency ---

    def claim_or_recall(self: Self, key: str, scope: Literal["confirm", "cancel"]) -> ClaimResult:
        # Atomic claim: INSERT OR IGNORE closes the TOCTOU window. cursor.rowcount
        # reports 1 if this caller's INSERT happened, 0 if a prior row already
        # existed. Then a single SELECT decides recalled vs in_progress for the
        # rowcount==0 case.
        with self._write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys"
                "(key, scope, booking_id, response_blob, created_at)"
                " VALUES (?, ?, NULL, NULL, ?)",
                (key, scope, datetime.now(UTC).isoformat()),
            )
            if cur.rowcount == 1:
                return ClaimResult(status="new", booking_id=None)
            row = conn.execute(
                "SELECT booking_id, response_blob FROM idempotency_keys WHERE key = ?",
                (key,),
            ).fetchone()
        booking_id: str | None = row[0]
        response_blob: str | None = row[1]
        if booking_id is not None and response_blob is not None:
            return ClaimResult(status="recalled", booking_id=booking_id)
        return ClaimResult(status="in_progress", booking_id=None)

    def finalize_idempotency(self: Self, key: str, booking: Booking) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE idempotency_keys SET booking_id = ?, response_blob = ? WHERE key = ?",
                (booking.booking_id, booking.model_dump_json(), key),
            )

    def release_claim(self: Self, key: str, scope: Literal["confirm", "cancel"]) -> None:
        # Delete only unfinalized claims. The `booking_id IS NULL` guard ensures we
        # never remove a finalized record — release is idempotent and safe to call
        # on already-finalized keys (no-op) or never-claimed keys (no-op).
        with self._write() as conn:
            conn.execute(
                "DELETE FROM idempotency_keys WHERE key = ? AND scope = ? AND booking_id IS NULL",
                (key, scope),
            )

    # --- Intent-bound idempotency (cross-session) ---

    def find_active_booking_by_intent_hash(self: Self, intent_hash_hex: str) -> Booking | None:
        row = self._conn.execute(
            "SELECT booking_id FROM bookings"
            " WHERE intent_hash = ?"
            "   AND status NOT IN ('completed','cancelled','failed')"
            " ORDER BY created_at ASC"
            " LIMIT 1",
            (intent_hash_hex,),
        ).fetchone()
        if row is None:
            return None
        return self.get_booking(row[0])

    def count_terminal_bookings_by_intent_hash(self: Self, intent_hash_hex: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM bookings"
            " WHERE intent_hash = ?"
            "   AND status IN ('completed','cancelled','failed')",
            (intent_hash_hex,),
        ).fetchone()
        return int(row[0]) if row else 0

    def set_booking_intent_hash(self: Self, booking_id: str, intent_hash_hex: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE bookings SET intent_hash = ? WHERE booking_id = ?",
                (intent_hash_hex, booking_id),
            )

    # --- Pending confirmations (restart-survival) ---

    def put_pending_confirmation(
        self: Self,
        subject_id: str,
        session_id: str,
        request_json: str,
        expires_at: datetime,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pending_confirmations"
                "(subject_id, session_id, request_json, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    subject_id,
                    session_id,
                    request_json,
                    datetime.now(UTC).isoformat(),
                    expires_at.isoformat(),
                ),
            )

    def pop_pending_confirmation(self: Self, subject_id: str) -> ConfirmationRequest | None:
        row = self._conn.execute(
            "SELECT request_json FROM pending_confirmations WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()
        if row is None:
            return None
        req = ConfirmationRequest.model_validate_json(row[0])
        with self._write() as conn:
            conn.execute(
                "DELETE FROM pending_confirmations WHERE subject_id = ?",
                (subject_id,),
            )
        return req

    def list_pending_confirmations(self: Self, now: datetime) -> list[PendingConfirmationRecord]:
        """Unexpired pending confirmations. Read-only: a row in an older request shape is
        skipped here and left for :meth:`purge_undecodable_pending_confirmations`."""
        rows = self._conn.execute(
            "SELECT subject_id, session_id, request_json FROM pending_confirmations"
            " WHERE expires_at > ?",
            (now.isoformat(),),
        ).fetchall()
        records: list[PendingConfirmationRecord] = []
        for _subject_id, session_id, request_json in rows:
            try:
                request = ConfirmationRequest.model_validate_json(request_json)
            except ValidationError:
                continue
            records.append(PendingConfirmationRecord(session_id=session_id, request=request))
        return records

    def purge_undecodable_pending_confirmations(self: Self) -> int:
        """Delete pending confirmations written in an older request shape. Returns how many.

        No channel can answer such a row any more, so it is dropped like an expired one.
        Each is logged by ids only, never the summary (invariant 8).
        """
        rows = self._conn.execute(
            "SELECT subject_id, session_id, request_json FROM pending_confirmations"
        ).fetchall()
        purged = 0
        for subject_id, session_id, request_json in rows:
            try:
                ConfirmationRequest.model_validate_json(request_json)
            except ValidationError:
                _log.warning(
                    "state_store.pending_confirmation_undecodable",
                    subject_id=subject_id,
                    session_id=session_id,
                )
                with self._write() as conn:
                    conn.execute(
                        "DELETE FROM pending_confirmations WHERE subject_id = ?", (subject_id,)
                    )
                purged += 1
        return purged
