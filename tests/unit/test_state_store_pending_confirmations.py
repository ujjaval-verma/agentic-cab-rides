"""Tests for pending_confirmations table — spec §10a T30 (restart-survival)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.core.ports import ConfirmationRequest
from agentic_cab.core.types import Money


def _req(
    subject_id: str = "draft-pc-1",
    seconds_until_expiry: float = 60.0,
) -> ConfirmationRequest:
    return ConfirmationRequest(
        subject_id=subject_id,
        subject_kind="draft",
        summary="Book UberX $15.00?",
        fingerprint="a" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=datetime.now(UTC) + timedelta(seconds=seconds_until_expiry),
    )


@pytest.fixture
def store(tmp_path: Path) -> SqliteStateStore:
    s = SqliteStateStore(db_path=tmp_path / "state.db")
    s.apply_schema()
    return s


def test_put_then_list_returns_request(store: SqliteStateStore) -> None:
    req = _req(subject_id="s1")
    store.put_pending_confirmation(
        subject_id=req.subject_id,
        session_id="sess-1",
        request_json=req.model_dump_json(),
        expires_at=req.expires_at,
    )
    results = store.list_pending_confirmations(now=datetime.now(UTC))
    assert len(results) == 1  # noqa: S101 pytest assertion
    assert results[0].session_id == "sess-1"  # noqa: S101 pytest assertion
    assert results[0].request.subject_id == "s1"  # noqa: S101 pytest assertion
    assert results[0].request.summary == req.summary  # noqa: S101 pytest assertion


def test_pop_returns_request_and_removes_it(store: SqliteStateStore) -> None:
    req = _req(subject_id="s2")
    store.put_pending_confirmation(
        subject_id=req.subject_id,
        session_id="sess-2",
        request_json=req.model_dump_json(),
        expires_at=req.expires_at,
    )

    popped = store.pop_pending_confirmation("s2")
    assert popped is not None  # noqa: S101 pytest assertion
    assert popped.subject_id == "s2"  # noqa: S101 pytest assertion

    # Row must be gone now.
    after = store.list_pending_confirmations(now=datetime.now(UTC))
    assert all(r.request.subject_id != "s2" for r in after)  # noqa: S101 pytest assertion


def test_list_filters_expired_entries(store: SqliteStateStore) -> None:
    now = datetime.now(UTC)

    expired_req = _req(subject_id="s-expired", seconds_until_expiry=1.0)
    active_req = _req(subject_id="s-active", seconds_until_expiry=3600.0)

    store.put_pending_confirmation(
        subject_id=expired_req.subject_id,
        session_id="sess-x",
        request_json=expired_req.model_dump_json(),
        expires_at=now - timedelta(seconds=1),  # already expired
    )
    store.put_pending_confirmation(
        subject_id=active_req.subject_id,
        session_id="sess-a",
        request_json=active_req.model_dump_json(),
        expires_at=active_req.expires_at,
    )

    results = store.list_pending_confirmations(now=now)
    ids = {r.request.subject_id for r in results}
    assert "s-active" in ids  # noqa: S101 pytest assertion
    assert "s-expired" not in ids  # noqa: S101 pytest assertion


def _seed_old_and_current(store: SqliteStateStore) -> None:
    expires_at = datetime.now(UTC) + timedelta(seconds=600)
    old_shape = {
        "subject_id": "s-old",
        "subject_kind": "draft",
        "summary": "Book UberX $15.00?",
        "fingerprint": "a" * 64,
        "details": {"price_cents": 1500},
        "expires_at": expires_at.isoformat(),
    }
    store.put_pending_confirmation(
        subject_id="s-old",
        session_id="sess-old",
        request_json=json.dumps(old_shape),
        expires_at=expires_at,
    )
    current = _req(subject_id="s-new")
    store.put_pending_confirmation(
        subject_id=current.subject_id,
        session_id="sess-new",
        request_json=current.model_dump_json(),
        expires_at=current.expires_at,
    )


def test_purge_drops_a_row_that_no_longer_validates(store: SqliteStateStore) -> None:
    """A row in an old request shape is treated as expired, so the web startup flush survives."""
    _seed_old_and_current(store)

    with capture_logs() as captured:
        purged = store.purge_undecodable_pending_confirmations()

    assert purged == 1  # noqa: S101 pytest assertion
    assert [e["event"] for e in captured] == ["state_store.pending_confirmation_undecodable"]  # noqa: S101 pytest assertion
    assert captured[0]["subject_id"] == "s-old"  # noqa: S101 pytest assertion
    results = store.list_pending_confirmations(now=datetime.now(UTC))
    assert [r.request.subject_id for r in results] == ["s-new"]  # noqa: S101 pytest assertion
    # Dropped, not just skipped: a second purge finds nothing to log.
    with capture_logs() as again:
        assert store.purge_undecodable_pending_confirmations() == 0  # noqa: S101 pytest assertion
    assert again == []  # noqa: S101 pytest assertion


def test_list_skips_an_undecodable_row_without_deleting_it(store: SqliteStateStore) -> None:
    """Listing is read-only: the undecodable row is left for the purge to drop."""
    _seed_old_and_current(store)

    results = store.list_pending_confirmations(now=datetime.now(UTC))

    assert [r.request.subject_id for r in results] == ["s-new"]  # noqa: S101 pytest assertion
    assert store.purge_undecodable_pending_confirmations() == 1  # noqa: S101 pytest assertion


def test_pop_unknown_subject_returns_none(store: SqliteStateStore) -> None:
    result = store.pop_pending_confirmation("nonexistent-id")
    assert result is None  # noqa: S101 pytest assertion
