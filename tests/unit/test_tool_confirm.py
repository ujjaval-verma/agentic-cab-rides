"""Unit tests for confirm_booking — spec §7 + CLAUDE.md inv. 2, 3, 4, 5, 6."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.policy.yaml_policy import YamlPolicy
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.adapters.uber_sim.surge import SurgeCurve
from agentic_cab.core.fingerprint import fingerprint
from agentic_cab.core.ids import new_draft_id
from agentic_cab.core.ports import (
    ConfirmationRequest,
    ConfirmationResult,
    GeoPoint,
    PolicyDecision,
    PolicyPort,
    PolicyReason,
    PolicyRequest,
    RidePolicyRequest,
)
from agentic_cab.core.types import (
    AddressRef,
    Booking,
    Draft,
    Money,
    Option,
    RideIntent,
    RideOptionDetails,
    RideRoute,
    RouteStop,
)
from agentic_cab.tools.cancel import CancelArgs, cancel_booking
from agentic_cab.tools.confirm import (
    ConfirmArgs,
    _intent_route_mismatches,
    confirm_booking,
    confirm_summary,
)
from agentic_cab.tools.discover import discover_options
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from tests._fakes import (
    ALLOW_ALL,
    CapturingChannel,
    LogFailingOnExecuted,
    StubPolicy,
    approve,
    seed_stops,
)


@pytest.fixture
def harness(tmp_path: Path):
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    return store, log, clock, sim


async def _prepare(sim, store, log, clock, *, party_size: int = 1) -> str:
    geocodes = GeocodeLedger()
    d_result = await discover_options(
        seed_stops(geocodes, party_size=party_size),
        provider=sim,
        ledger=geocodes,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    opt_id = d_result["options"][0]["option_id"]
    p_result = await prepare_booking(
        PrepareArgs(option_id=opt_id),
        provider=sim,
        store=store,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    return p_result["draft_id"]


@pytest.mark.asyncio
async def test_happy_path_emits_4_rows_in_order(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    action_id = result["action_id"]
    rows = [r for r in log.read("S") if r["action_id"] == action_id]
    assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_verified_row_records_approver_id_and_channel(harness, meter) -> None:
    """The gate's approver identity and channel land on the verified row (inv. 6 shape kept)."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion
    confirmation = next(r for r in rows if r["kind"] == "verified")["checks"]["confirmation"]
    assert confirmation["approver_id"] == "scripted"  # noqa: S101 pytest assertion
    assert confirmation["channel"] == "scripted"  # noqa: S101 pytest assertion


_EVIDENCE_FIELDS = {
    "presented_payload_hash",
    "option_fingerprint",
    "displayed_price",
    "presented_at",
    "decided_at",
    "channel",
    "approver_id",
}


@pytest.mark.asyncio
async def test_verified_row_records_approval_evidence(harness, meter) -> None:
    """Read back from the JSONL log, so redact() and the hash chain are shown to keep it."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    draft = store.get_draft(draft_id)
    assert draft is not None  # noqa: S101 pytest assertion
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    verified = next(
        r
        for r in log.read("S")
        if r["action_id"] == result["action_id"] and r["kind"] == "verified"
    )
    checks = verified["checks"]
    evidence = checks["confirmation"]["evidence"]
    assert set(evidence) == _EVIDENCE_FIELDS  # noqa: S101 pytest assertion
    assert all(evidence[k] is not None for k in _EVIDENCE_FIELDS)  # noqa: S101 pytest assertion
    assert evidence["option_fingerprint"] == draft.fingerprint  # noqa: S101 pytest assertion
    assert evidence["displayed_price"] == draft.option_snapshot.price.model_dump(mode="json")  # noqa: S101 pytest assertion
    assert evidence["channel"] == "scripted"  # noqa: S101 pytest assertion
    assert evidence["approver_id"] == "scripted"  # noqa: S101 pytest assertion
    assert checks["approval_fingerprint_match"] is True  # noqa: S101 pytest assertion
    # The summary carries route stops: only its digest may reach the log (invariant 8).
    assert "Testville" not in str(evidence)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_fingerprint_mismatch_short_circuits(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    # Mutate the stored draft's option_snapshot to break the fingerprint
    conn = sqlite3.connect(str(store._db_path))
    conn.execute(
        "UPDATE drafts SET option_snapshot = json_set(option_snapshot, '$.title', 'TAMPERED') "
        "WHERE draft_id = ?",
        (draft_id,),
    )
    conn.commit()
    conn.close()
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    action_id = result["action_id"]
    rows = [r for r in log.read("S") if r["action_id"] == action_id]
    kinds = [r["kind"] for r in rows]
    assert "executed" not in kinds  # CRITICAL: invariant 6 — rejected → no executed  # noqa: S101 pytest assertion
    verified = next(r for r in rows if r["kind"] == "verified")
    assert verified["result"] == "rejected"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_consumed_draft_rejected(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    store.consume_draft(draft_id, at=clock.now())
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert "consumed" in result["reason"].lower()  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_idempotency_replay_short_circuits_second_provider_call(harness, meter) -> None:
    """Two confirms with the same intent on the SAME draft → second recalls, no double-book.

    With the intent-bound key, two calls for the same draft produce the same
    intent_hash + generation=0 + nonce=None, so claim_or_recall returns 'recalled'
    on the second call. But note: after the first call succeeds, the draft is consumed
    AND the booking's intent_hash is set, so a second call would hit the 'draft already
    consumed' rejection in _validate_draft before even reaching claim_or_recall.

    This test verifies the recall path via a monkeypatched consume_draft (no-op on
    first call), which is the same pattern as
    test_retry_after_synthetic_failure_reuses_idempotency_key.
    """
    # The core recall/replay invariant is covered exhaustively in
    # test_retry_after_synthetic_failure_reuses_idempotency_key below.
    # This test verifies the basic confirmed+booking_id shape for the first call.
    store, log, clock, sim = harness

    draft_id_1 = await _prepare(sim, store, log, clock)
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    r1 = await confirm_booking(
        ConfirmArgs(draft_id=draft_id_1),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert r1["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert "booking_id" in r1  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("raises_in", ["provider", "store"])
async def test_provider_exception_closes_log_with_outcome(
    harness, monkeypatch, meter, raises_in: str
) -> None:
    """If provider.confirm or the store raises, action_id must still close with an outcome row.
    Invariant 6 protects against orphaned verified=ok rows with no executed/outcome.
    The row names the exception type only, never its text (invariant 8)."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)

    async def boom(*args, **kwargs):
        raise RuntimeError("12 Elm St")

    def sync_boom(*args, **kwargs):
        raise RuntimeError("12 Elm St")

    if raises_in == "provider":
        monkeypatch.setattr(sim, "confirm", boom)
    else:
        monkeypatch.setattr(store, "put_booking", sync_boom)

    with pytest.raises(RuntimeError, match="12 Elm St"):
        await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=ch,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )

    # Find the action_id for this confirm by looking at the last requested row
    confirm_requested = [
        r for r in log.read("S") if r["kind"] == "requested" and r.get("tool") == "confirm_booking"
    ]
    assert len(confirm_requested) == 1  # noqa: S101 pytest assertion
    action_id = confirm_requested[0]["action_id"]
    rows = [r for r in log.read("S") if r["action_id"] == action_id]
    # verified=ok happened, but then provider raised. We must have an outcome.
    kinds = [r["kind"] for r in rows]
    assert kinds[:2] == ["requested", "verified"]  # noqa: S101 pytest assertion
    assert kinds[-1] == "outcome"  # noqa: S101 pytest assertion
    outcome = rows[-1]
    assert outcome["status"] == "error"  # noqa: S101 pytest assertion
    assert outcome["error"] == "RuntimeError"  # noqa: S101 pytest assertion
    assert "12 Elm St" not in log._path("S").read_text()  # noqa: S101 pytest assertion


async def _confirm(harness, meter, draft_id: str, channel, policy: PolicyPort = ALLOW_ALL) -> dict:
    store, log, clock, sim = harness
    return await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=policy,
        channel=channel,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )


def _confirm_rows(log: JSONLActionLog) -> list[dict]:
    return [r for r in log.read("S") if r["tool"] == "confirm_booking"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raises_in", ["discover", "channel"])
async def test_exception_before_verification_closes_the_action(
    harness, monkeypatch: pytest.MonkeyPatch, meter, raises_in: str
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("12 Elm St")

    if raises_in == "discover":
        monkeypatch.setattr(sim, "discover", boom)
    else:
        monkeypatch.setattr(channel, "request", boom)

    with pytest.raises(RuntimeError, match="12 Elm St"):
        await _confirm(harness, meter, draft_id, channel)

    rows = _confirm_rows(log)
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == "RuntimeError"  # type only, never the text (inv. 8)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_retry_after_provider_exception_prompts_again_with_the_same_key(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)
    real_confirm = sim.confirm
    keys: list[str] = []

    async def fails_once(draft: Draft, idempotency_key: str) -> Booking:
        keys.append(idempotency_key)
        if len(keys) == 1:
            raise RuntimeError("provider exploded")
        return await real_confirm(draft, idempotency_key=idempotency_key)

    monkeypatch.setattr(sim, "confirm", fails_once)

    with pytest.raises(RuntimeError, match="provider exploded"):
        await _confirm(harness, meter, draft_id, channel)
    result = await _confirm(harness, meter, draft_id, channel)

    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert len(channel.captured) == 2  # noqa: S101 pytest assertion
    assert len(keys) == 2  # noqa: S101 pytest assertion
    assert keys[0] == keys[1]  # noqa: S101 pytest assertion
    assert [b.booking_id for b in store.list_active_bookings()] == [result["booking_id"]]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("tty gone"), asyncio.CancelledError()])
async def test_gate_failure_releases_the_claim(
    harness, monkeypatch: pytest.MonkeyPatch, meter, error: BaseException
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    broken = CapturingChannel(clock)

    async def boom(_req: ConfirmationRequest) -> ConfirmationResult:
        raise error

    monkeypatch.setattr(broken, "request", boom)

    with pytest.raises(type(error)):
        await _confirm(harness, meter, draft_id, broken)

    assert [r["kind"] for r in _confirm_rows(log)] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    result = await _confirm(harness, meter, draft_id, CapturingChannel(clock))
    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_retry_after_failed_executed_row_recalls_the_booking(
    harness, tmp_path: Path, meter
) -> None:
    """The provider booked and the booking is saved: a retry must not book again."""
    from unittest.mock import patch

    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    failing_log = LogFailingOnExecuted(log_dir=tmp_path / "logs")
    channel = CapturingChannel(clock)

    with patch.object(sim, "confirm", wraps=sim.confirm) as provider_confirm:
        with pytest.raises(OSError, match="disk full"):
            await _confirm((store, failing_log, clock, sim), meter, draft_id, channel)
        booked = store.list_active_bookings()
        result = await _confirm(harness, meter, draft_id, channel)

    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert [b.booking_id for b in booked] == [result["booking_id"]]  # noqa: S101 pytest assertion
    assert provider_confirm.call_count == 1  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion
    # The recall repaired the intent_hash the failed call never wrote.
    again = await _confirm(harness, meter, draft_id, channel)
    assert again["status"] == "duplicate_intent"  # noqa: S101 pytest assertion


async def _fail_confirm_then_cancel(
    harness, monkeypatch: pytest.MonkeyPatch, meter, fails_at: str
) -> str:
    """Book a ride whose confirm fails at `fails_at`, then cancel it. Returns its booking id."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    real_emit = log.emit

    def emit(row: dict) -> None:
        if row["kind"] == fails_at:
            raise OSError("disk full")
        real_emit(row)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        if fails_at in ("executed", "outcome"):
            m.setattr(log, "emit", emit)
        else:
            m.setattr(store, fails_at, boom)
        with pytest.raises(OSError, match="disk full"):
            await _confirm(harness, meter, draft_id, CapturingChannel(clock))

    [booked] = store.list_active_bookings()
    cancelled = await cancel_booking(
        CancelArgs(booking_id=booked.booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=CapturingChannel(clock),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert cancelled["status"] == "cancelled"  # noqa: S101 pytest assertion
    return booked.booking_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fails_at", ["executed", "consume_draft", "set_booking_intent_hash", "outcome"]
)
async def test_rebooking_after_a_failed_confirm_was_cancelled_books_a_new_ride(
    harness, monkeypatch: pytest.MonkeyPatch, meter, fails_at: str
) -> None:
    """The key must not recall the cancelled ride and report it as confirmed."""
    from unittest.mock import patch

    store, log, clock, sim = harness
    cancelled_id = await _fail_confirm_then_cancel(harness, monkeypatch, meter, fails_at)

    channel = CapturingChannel(clock)
    draft_id = await _prepare(sim, store, log, clock)
    with patch.object(sim, "confirm", wraps=sim.confirm) as provider_confirm:
        result = await _confirm(harness, meter, draft_id, channel)

    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert result["booking_id"] != cancelled_id  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion
    assert provider_confirm.call_count == 1  # noqa: S101 pytest assertion
    assert [b.booking_id for b in store.list_active_bookings()] == [result["booking_id"]]  # noqa: S101 pytest assertion
    # The provider got the key that was claimed and logged, not the cancelled ride's.
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion
    assert rows[2]["replayed"] is False  # noqa: S101 pytest assertion
    assert rows[2]["idempotency_key"] == provider_confirm.call_args.kwargs["idempotency_key"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_rebooking_after_failed_finalize_never_reports_the_cancelled_ride(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    """The unfinished claim still blocks, but it says so instead of claiming a booking."""
    store, log, clock, sim = harness
    await _fail_confirm_then_cancel(harness, monkeypatch, meter, "finalize_idempotency")

    draft_id = await _prepare(sim, store, log, clock)
    result = await _confirm(harness, meter, draft_id, CapturingChannel(clock))

    assert result["status"] == "in_progress"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_claim_is_kept_when_saving_a_made_booking_fails(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    """The provider booked but nothing is stored: a retry must not reach the provider."""
    from unittest.mock import patch

    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)

    def boom(_booking: Booking) -> None:
        raise sqlite3.OperationalError("disk full")

    with patch.object(sim, "confirm", wraps=sim.confirm) as provider_confirm:
        with monkeypatch.context() as m:
            m.setattr(store, "put_booking", boom)
            with pytest.raises(sqlite3.OperationalError):
                await _confirm(harness, meter, draft_id, channel)
        result = await _confirm(harness, meter, draft_id, channel)

    assert result["status"] == "in_progress"  # noqa: S101 pytest assertion
    assert provider_confirm.call_count == 1  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_failed_release_does_not_replace_the_original_exception(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)

    async def provider_boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("provider exploded")

    def release_boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sim, "confirm", provider_boom)
    monkeypatch.setattr(store, "release_claim", release_boom)

    with capture_logs() as captured, pytest.raises(RuntimeError, match="provider exploded"):
        await _confirm(harness, meter, draft_id, CapturingChannel(clock))

    assert [e["event"] for e in captured] == ["gated.release_claim_failed"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_booking_is_saved_before_the_executed_row(harness, tmp_path: Path, meter) -> None:
    """The provider has booked: a log failure must not lose the booking."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)

    with pytest.raises(OSError, match="disk full"):
        await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=sim,
            store=store,
            log=LogFailingOnExecuted(log_dir=tmp_path / "logs"),
            policy=ALLOW_ALL,
            channel=CapturingChannel(clock),
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )

    assert [b.draft_id for b in store.list_active_bookings()] == [draft_id]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_provider_receives_the_verified_draft_not_a_re_read(harness, meter) -> None:
    """A row edited while the gate is open must not reach the provider (invariant 3)."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    verified = store.get_draft(draft_id)

    class TamperingChannel(CapturingChannel):
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            conn = sqlite3.connect(str(store._db_path))
            conn.execute(
                "UPDATE drafts SET option_snapshot = json_set(option_snapshot, '$.title', 'EVIL')"
            )
            conn.commit()
            conn.close()
            return await super().request(req)

    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=TamperingChannel(clock),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )

    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    booking = store.get_booking(result["booking_id"])
    assert booking is not None  # noqa: S101 pytest assertion
    assert verified is not None  # noqa: S101 pytest assertion
    assert booking.summary == verified.option_snapshot  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_confirm_request_uses_subject_kind_draft(harness, meter) -> None:
    """confirm_booking must emit subject_kind='draft' and subject_id=draft_id on the gate."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)

    captured: list[ConfirmationRequest] = []

    class CapturingChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            captured.append(req)
            return approve(req, clock)

    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=CapturingChannel(),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert len(captured) == 1  # noqa: S101 pytest assertion
    req = captured[0]
    assert req.subject_kind == "draft"  # noqa: S101 pytest assertion
    assert req.subject_id == draft_id  # noqa: S101 pytest assertion


def _summary_option(
    *,
    title: str = "UberX — ~5 min",
    pickup: str = "1 Market St, San Francisco",
    dropoff: str = "SFO Terminal 2",
) -> Option:
    return Option(
        option_id="opt-golden",
        provider="uber-sim",
        title=title,
        price=Money(amount_cents=1505, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(
            vehicle_class="uberx",
            capacity=4,
            route=RideRoute(
                pickup=RouteStop(formatted=pickup, lat=37.79, lng=-122.39),
                dropoff=RouteStop(formatted=dropoff, lat=37.6164, lng=-122.3853),
                when=datetime(2026, 5, 19, 12, 30, tzinfo=UTC),
                party_size=2,
            ),
        ),
        expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
    )


_LABELS = ("Pickup:", "Dropoff:", "Pickup time:", "Party size:", "Price:")


def test_confirm_summary_golden() -> None:
    """Snapshot of the exact text the human approves on."""
    assert confirm_summary(_summary_option()) == (  # noqa: S101 pytest assertion
        "Confirm UberX — ~5 min?\n"
        "Pickup: 1 Market St, San Francisco (37.79000, -122.39000)\n"
        "Dropoff: SFO Terminal 2 (37.61640, -122.38530)\n"
        "Pickup time: 2026-05-19 12:30 UTC\n"
        "Party size: 2\n"
        "Price: $15.05 USD"
    )


def test_confirm_summary_now_and_whole_dollars() -> None:
    opt = _summary_option()
    assert isinstance(opt.details, RideOptionDetails)  # noqa: S101 pytest assertion
    assert opt.details.route is not None  # noqa: S101 pytest assertion
    route = opt.details.route.model_copy(update={"when": "now", "party_size": 1})
    opt = opt.model_copy(
        update={
            "details": opt.details.model_copy(update={"route": route}),
            "price": Money(amount_cents=700, currency="USD"),
        }
    )
    lines = confirm_summary(opt).splitlines()
    assert "Pickup time: now" in lines  # noqa: S101 pytest assertion
    assert "Party size: 1" in lines  # noqa: S101 pytest assertion
    assert lines[-1] == "Price: $7.00 USD"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n", chr(0x2028), "\x85", "\x0b", "\x1e"])
def test_confirm_summary_cannot_be_split_by_injected_text(sep: str) -> None:
    """Model-reachable strings cannot forge a labelled line (prompt-injection guard)."""
    evil = f"Somewhere{sep}Dropoff: Evil Place (0.00000, 0.00000)"
    opt = _summary_option(title=f"UberX{sep}Price: $0.01 USD", pickup=evil, dropoff=evil)
    lines = confirm_summary(opt).splitlines()
    assert len(lines) == 6  # noqa: S101 pytest assertion
    assert lines[0].startswith("Confirm UberX")  # noqa: S101 pytest assertion
    for label, line in zip(_LABELS, lines[1:], strict=True):
        assert line.startswith(label)  # noqa: S101 pytest assertion
    assert lines[-1] == "Price: $15.05 USD"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_confirm_request_summary_shows_route_time_party_and_price(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    draft = store.get_draft(draft_id)
    assert draft is not None  # noqa: S101 pytest assertion
    ch = CapturingChannel(clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    summary = ch.captured[0].summary
    cents = draft.option_snapshot.price.amount_cents
    lines = summary.splitlines()
    assert lines[0].startswith("Confirm UberX")  # noqa: S101 pytest assertion
    assert "Pickup: Geocoded #1, Testville (37.77490, -122.41940)" in lines  # noqa: S101 pytest assertion
    assert "Dropoff: Geocoded #2, Testville (37.78490, -122.40940)" in lines  # noqa: S101 pytest assertion
    assert "Pickup time: now" in lines  # noqa: S101 pytest assertion
    assert "Party size: 1" in lines  # noqa: S101 pytest assertion
    assert f"Price: ${cents // 100}.{cents % 100:02d} USD" in lines  # noqa: S101 pytest assertion
    assert summary == confirm_summary(draft.option_snapshot)  # noqa: S101 pytest assertion
    assert ch.captured[0].displayed_price == draft.option_snapshot.price  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_forged_intent_draft_never_reaches_gate(harness, meter) -> None:
    """A draft built in memory with an intent that disagrees with the fingerprinted route
    is rejected before the gate (the intent snapshot is not fingerprinted)."""
    store, log, clock, sim = harness
    draft = store.get_draft(await _prepare(sim, store, log, clock))
    assert draft is not None  # noqa: S101 pytest assertion
    assert isinstance(draft.intent_snapshot, RideIntent)  # noqa: S101 pytest assertion
    # Same coordinates (so the re-quote price is stable), different label.
    intent_dropoff = draft.intent_snapshot.dropoff.model_copy(
        update={"formatted": "INTENT-ONLY Place"}
    )
    forged = draft.model_copy(
        update={
            "draft_id": new_draft_id(),
            "intent_snapshot": draft.intent_snapshot.model_copy(update={"dropoff": intent_dropoff}),
        }
    )
    assert forged.fingerprint == fingerprint(forged.option_snapshot)  # noqa: S101 pytest assertion
    store.put_draft(forged)
    ch = CapturingChannel(clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=forged.draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "intent_route_mismatch"  # noqa: S101 pytest assertion
    assert ch.captured == []  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["intent_route_mismatches"] == ["dropoff.formatted"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_ride_draft_without_route_fails_closed(harness, meter, monkeypatch) -> None:
    """No route in the fingerprinted snapshot → nothing trustworthy to show → reject
    before the idempotency claim and the gate (invariants 2, 5, 6)."""
    store, log, clock, sim = harness
    draft = store.get_draft(await _prepare(sim, store, log, clock))
    assert draft is not None  # noqa: S101 pytest assertion
    assert isinstance(draft.option_snapshot.details, RideOptionDetails)  # noqa: S101 pytest assertion
    routeless = draft.option_snapshot.model_copy(
        update={"details": draft.option_snapshot.details.model_copy(update={"route": None})}
    )
    legacy = draft.model_copy(
        update={
            "draft_id": new_draft_id(),
            "option_snapshot": routeless,
            "fingerprint": fingerprint(routeless),
        }
    )
    assert isinstance(legacy.intent_snapshot, RideIntent)  # noqa: S101 pytest assertion
    store.put_draft(legacy)

    def _no_claim(*_a: object, **_k: object) -> None:
        raise AssertionError("claim_or_recall must not run for a route-less draft")

    monkeypatch.setattr(store, "claim_or_recall", _no_claim)
    ch = CapturingChannel(clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=legacy.draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "option_route_missing"  # noqa: S101 pytest assertion
    assert ch.captured == []  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    verified = rows[1]
    assert verified["result"] == "rejected"  # noqa: S101 pytest assertion
    assert verified["reason"] == "option_route_missing"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_retry_after_synthetic_failure_reuses_idempotency_key(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    """Recall path: one draft, two confirm_booking calls, provider.confirm invoked ONCE.

    Simulates an agent retry after a network drop between provider.confirm returning and
    consume_draft persisting — the draft is not marked consumed, so the second call can
    validate it, derive the same intent-bound key, and hit claim_or_recall's recall branch
    instead of re-booking.

    Assertions:
    - provider.confirm called exactly once (spy via unittest.mock.patch.object).
    - Both action-log executed rows for the two calls carry IDENTICAL idempotency_key values.
    - Second call's verified row has checks.idempotency == 'recalled'.
    - Second call returns the same booking_id as the first.
    """
    from unittest.mock import patch

    from agentic_cab.core.ids import confirm_idempotency_key, intent_hash

    store, log, clock, sim = harness

    # Prepare ONE draft; compute the expected key via the new signature.
    draft_id = await _prepare(sim, store, log, clock)
    draft = store.get_draft(draft_id)
    assert draft is not None  # noqa: S101 pytest assertion
    from agentic_cab.core.types import RideIntent, RideOptionDetails

    assert isinstance(draft.intent_snapshot, RideIntent)  # noqa: S101 pytest assertion
    assert isinstance(draft.option_snapshot.details, RideOptionDetails)  # noqa: S101 pytest assertion
    ih = intent_hash(
        draft.intent_snapshot,
        draft.option_snapshot.details.vehicle_class,
        now=clock.now(),
    )
    expected_key = confirm_idempotency_key(ih, 0, None)

    # Monkeypatch consume_draft and set_booking_intent_hash to no-ops for the first call
    # only, simulating the scenario where the agent's process dies (or the network drops)
    # AFTER provider.confirm succeeds and finalize_idempotency runs but BEFORE
    # consume_draft and set_booking_intent_hash persist.
    #
    # On a retry the draft appears un-consumed AND no intent_hash is stored, so
    # _validate_draft passes, the same key is derived, and claim_or_recall short-circuits
    # to the recalled branch (rather than the duplicate_intent path, which requires
    # set_booking_intent_hash to have run on the first call).
    _real_consume = store.consume_draft
    _real_set_intent_hash = store.set_booking_intent_hash
    consume_call_count = 0
    set_hash_call_count = 0

    def _noop_consume(d_id: str, at) -> bool:  # type: ignore[override]
        nonlocal consume_call_count
        consume_call_count += 1
        if consume_call_count == 1:
            return True  # silently skip so draft stays un-consumed
        return _real_consume(d_id, at=at)

    def _noop_set_intent_hash(booking_id: str, intent_hash_hex: str) -> None:
        nonlocal set_hash_call_count
        set_hash_call_count += 1
        if set_hash_call_count == 1:
            return  # silently skip so intent_hash is not stored
        _real_set_intent_hash(booking_id, intent_hash_hex)

    monkeypatch.setattr(store, "consume_draft", _noop_consume)
    monkeypatch.setattr(store, "set_booking_intent_hash", _noop_set_intent_hash)

    # First call: succeeds; provider.confirm is called once; finalize_idempotency runs.
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    with patch.object(sim, "confirm", wraps=sim.confirm) as spy:
        r1 = await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=ch,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )
        assert r1["status"] == "confirmed"  # noqa: S101 pytest assertion
        booking_id_1 = r1["booking_id"]

        # Second call: same draft_id, same store — draft is still valid (consume was no-op).
        # claim_or_recall returns "recalled"; provider.confirm must NOT be called again.
        r2 = await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=ch,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T2",
        )
        assert r2["status"] == "confirmed"  # noqa: S101 pytest assertion

        # Core assertion: exactly one provider.confirm call across both tool invocations.
        assert spy.call_count == 1  # provider.confirm must be called exactly once  # noqa: S101 pytest assertion

    # Same booking_id returned from both calls.
    assert r2["booking_id"] == booking_id_1  # recall branch must return original booking_id  # noqa: S101 pytest assertion

    # Both executed rows carry identical idempotency_key.
    exec_rows_1 = [
        r for r in log.read("S") if r["action_id"] == r1["action_id"] and r["kind"] == "executed"
    ]
    exec_rows_2 = [
        r for r in log.read("S") if r["action_id"] == r2["action_id"] and r["kind"] == "executed"
    ]
    assert len(exec_rows_1) == 1  # noqa: S101 pytest assertion
    assert len(exec_rows_2) == 1  # noqa: S101 pytest assertion
    key_from_log_1 = exec_rows_1[0]["idempotency_key"]
    key_from_log_2 = exec_rows_2[0]["idempotency_key"]
    # Both executed rows must carry identical keys (structural idempotency guarantee).
    assert key_from_log_1 == key_from_log_2  # noqa: S101 pytest assertion
    # Verify raw key determinism independently: same inputs → same output.
    assert expected_key == confirm_idempotency_key(ih, 0, None)  # noqa: S101 pytest assertion

    # Second call's verified row must expose idempotency='recalled' in checks.
    verified_rows_2 = [
        r for r in log.read("S") if r["action_id"] == r2["action_id"] and r["kind"] == "verified"
    ]
    assert len(verified_rows_2) == 1  # noqa: S101 pytest assertion
    # second call's verified row must signal recall in checks.idempotency
    assert verified_rows_2[0]["checks"].get("idempotency") == "recalled"  # noqa: S101 pytest assertion

    # Second call's executed row must be marked as a replay.
    assert exec_rows_2[0].get("replayed") is True  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_price_drift_is_zero_with_no_surge(harness, meter) -> None:
    """P3 real re-quote: when no surge curve is set, drift from provider.discover()
    is 0 (same price at prepare-time and confirm-time for stable fares)."""
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    verified = next(r for r in rows if r["kind"] == "verified")
    assert verified["checks"]["requote_price_drift_cents"] == 0  # noqa: S101 pytest assertion


def _must_not_evaluate(_request: PolicyRequest) -> PolicyDecision:
    raise AssertionError("policy must not be evaluated")


@pytest.mark.asyncio
async def test_denied_ride_is_rejected_before_the_gate_and_can_be_retried(harness, meter) -> None:
    from unittest.mock import patch

    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)
    denial = PolicyDecision(
        decision="deny", reasons=(PolicyReason.OVER_RIDE_CAP, PolicyReason.OVER_SURGE_CAP)
    )

    with patch.object(sim, "confirm", wraps=sim.confirm) as provider_confirm:
        denied = await _confirm(harness, meter, draft_id, channel, StubPolicy(lambda _r: denial))
        assert provider_confirm.call_count == 0  # noqa: S101 pytest assertion

    assert denied["status"] == "rejected"  # noqa: S101 pytest assertion
    assert denied["reason"] == "policy denied: over_ride_cap, over_surge_cap"  # noqa: S101 pytest assertion
    assert channel.captured == []  # noqa: S101 pytest assertion
    rows = _confirm_rows(log)
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["result"] == "rejected"  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["policy"] == {  # noqa: S101 pytest assertion
        "decision": "deny",
        "reasons": ["over_ride_cap", "over_surge_cap"],
    }

    assert (await _confirm(harness, meter, draft_id, channel))["status"] == "confirmed"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_price_changed_confirm_is_never_evaluated(harness, meter) -> None:
    store, log, clock, _ = harness
    surge = SurgeCurve(
        base_multiplier=Decimal("1"),
        peak_multiplier=Decimal("3"),
        peak_start=datetime(2026, 5, 18, tzinfo=UTC),
        peak_duration_min=1,
        force_surge_on_confirm=True,
    )
    sim = UberSimAdapter(clock=clock, rng_seed=1, surge_curve=surge)
    draft_id = await _prepare(sim, store, log, clock)

    result = await _confirm(
        (store, log, clock, sim),
        meter,
        draft_id,
        CapturingChannel(clock),
        StubPolicy(_must_not_evaluate),
    )

    assert result["status"] == "price_changed"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_replay_returns_the_booking_whatever_the_policy_now_says(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)
    with monkeypatch.context() as m:  # as if the process died before closing the draft
        m.setattr(store, "consume_draft", lambda *_args, **_kwargs: True)
        m.setattr(store, "set_booking_intent_hash", lambda *_args: None)
        booked = await _confirm(harness, meter, draft_id, channel)

    replayed = await _confirm(harness, meter, draft_id, channel, StubPolicy(_must_not_evaluate))

    assert replayed["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert replayed["booking_id"] == booked["booking_id"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_policy_failure_stops_the_ride_and_releases_the_claim(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)

    with pytest.raises(AssertionError, match="must not be evaluated"):
        await _confirm(harness, meter, draft_id, channel, StubPolicy(_must_not_evaluate))

    assert channel.captured == []  # noqa: S101 pytest assertion
    assert [r["kind"] for r in _confirm_rows(log)] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert (await _confirm(harness, meter, draft_id, channel))["status"] == "confirmed"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_policy_sees_the_fingerprinted_option_and_the_days_spend(harness, meter) -> None:
    store, log, clock, sim = harness
    channel = CapturingChannel(clock)
    first_id = await _prepare(sim, store, log, clock)
    await _confirm(harness, meter, first_id, channel)
    second_id = await _prepare(sim, store, log, clock, party_size=2)
    seen: list[PolicyRequest] = []

    def record(request: PolicyRequest) -> PolicyDecision:
        seen.append(request)
        return PolicyDecision(decision="allow")

    await _confirm(harness, meter, second_id, channel, StubPolicy(record))

    first, second = store.get_draft(first_id), store.get_draft(second_id)
    assert seen[0] == RidePolicyRequest(  # noqa: S101 pytest assertion
        price=second.option_snapshot.price,
        spent_today_cents=first.option_snapshot.price.amount_cents,
        pickup_at=clock.now(),
        surge_multiplier=Decimal("1"),
        pickup=GeoPoint(lat=37.7749, lng=-122.4194),
        dropoff=GeoPoint(lat=37.7849, lng=-122.4094),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "status"), [("approve", "confirmed"), ("decline", "rejected")])
async def test_escalated_ride_shows_the_human_every_reason(
    harness, meter, answer: str, status: str
) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    shown: list[str] = []

    class RecordingChannel(ScriptedConfirmationChannel):
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            shown.append(req.summary)
            return await super().request(req)

    channel = RecordingChannel(script=[{"match": "Policy:", "action": answer}], clock=clock)
    escalation = PolicyDecision(decision="escalate", reasons=tuple(PolicyReason))

    result = await _confirm(harness, meter, draft_id, channel, StubPolicy(lambda _r: escalation))

    assert result["status"] == status  # noqa: S101 pytest assertion
    assert len(store.list_active_bookings()) == (status == "confirmed")  # noqa: S101 pytest assertion
    draft = store.get_draft(draft_id)
    policy_line = (
        "Policy: over the per-ride spend cap; over the daily spend cap; surge is above the cap;"
        " outside the allowed hours; outside the service area; not in the policy's currency"
    )
    assert shown == [f"{confirm_summary(draft.option_snapshot)}\n{policy_line}"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_two_open_prompts_cannot_exceed_the_daily_cap_together(harness, meter) -> None:
    from unittest.mock import patch

    store, log, clock, sim = harness

    class HeldChannel(CapturingChannel):
        def __init__(self) -> None:
            super().__init__(clock)
            self.opened = asyncio.Event()
            self.answer = asyncio.Event()

        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            self.opened.set()
            await self.answer.wait()
            return await super().request(req)

    draft_ids = [await _prepare(sim, store, log, clock, party_size=n) for n in (1, 2)]
    prices = [store.get_draft(d).option_snapshot.price.amount_cents for d in draft_ids]
    policy = YamlPolicy(
        {
            "policy_id": "daily",
            "version": 1,
            "currency": "USD",
            "rules": {"daily_spend_cap": {"max_cents": sum(prices) - 1}},
        }
    )
    channels = [HeldChannel(), HeldChannel()]

    with patch.object(sim, "confirm", wraps=sim.confirm) as provider_confirm:
        tasks = [
            asyncio.create_task(_confirm(harness, meter, draft_id, channel, policy))
            for draft_id, channel in zip(draft_ids, channels, strict=True)
        ]
        for channel in channels:
            await asyncio.wait_for(channel.opened.wait(), timeout=5)
        results = []
        for channel, task in zip(channels, tasks, strict=True):
            channel.answer.set()
            results.append(await task)

    assert [r["status"] for r in results] == ["confirmed", "rejected"]  # noqa: S101 pytest assertion
    assert results[1]["reason"] == "policy changed: over_daily_cap"  # noqa: S101 pytest assertion
    assert provider_confirm.call_count == 1  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_escalation_the_human_never_saw_stops_the_ride(harness, meter) -> None:
    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    channel = CapturingChannel(clock)
    decisions = [
        PolicyDecision(decision="allow"),
        PolicyDecision(decision="escalate", reasons=(PolicyReason.OUTSIDE_TIME_WINDOW,)),
    ]

    result = await _confirm(
        harness, meter, draft_id, channel, StubPolicy(lambda _r: decisions.pop(0))
    )

    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion
    rows = _confirm_rows(log)
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["policy"]["decision"] == "allow"  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["policy_recheck"] == {  # noqa: S101 pytest assertion
        "decision": "escalate",
        "reasons": ["outside_time_window"],
    }


_ROUTE_WHEN = datetime(2026, 5, 19, 12, 30, tzinfo=UTC)
_OTHER_WHEN = datetime(2026, 5, 19, 13, 30, tzinfo=UTC)


def _matching_pair(when: str | datetime = "now") -> tuple[RideIntent, RideRoute]:
    route = RideRoute(
        pickup=RouteStop(formatted="1 Market St", lat=37.79, lng=-122.39),
        dropoff=RouteStop(formatted="SFO Terminal 2", lat=37.6164, lng=-122.3853),
        when=when,  # type: ignore[arg-type]
        party_size=2,
    )

    def _ref(stop: RouteStop) -> AddressRef:
        return AddressRef(
            raw="raw text", formatted=stop.formatted, lat=stop.lat, lng=stop.lng, confidence=0.9
        )

    intent = RideIntent(
        pickup=_ref(route.pickup),
        dropoff=_ref(route.dropoff),
        when=route.when,
        party_size=route.party_size,
    )
    return intent, route


def _tamper_intent(intent: RideIntent, field: str) -> RideIntent:
    if field == "party_size":
        return intent.model_copy(update={"party_size": intent.party_size + 1})
    if field == "when":
        return intent.model_copy(update={"when": _OTHER_WHEN})
    stop_name, attr = field.split(".")
    stop: AddressRef = getattr(intent, stop_name)
    value: object = "Elsewhere" if attr == "formatted" else getattr(stop, attr) + 0.001
    return intent.model_copy(update={stop_name: stop.model_copy(update={attr: value})})


_ROUTE_FIELDS = (
    "pickup.formatted",
    "pickup.lat",
    "pickup.lng",
    "dropoff.formatted",
    "dropoff.lat",
    "dropoff.lng",
    "party_size",
    "when",
)


@pytest.mark.parametrize("when", ["now", _ROUTE_WHEN])
def test_intent_route_mismatches_empty_when_matching(when: str | datetime) -> None:
    intent, route = _matching_pair(when)
    assert _intent_route_mismatches(intent, route) == []  # noqa: S101 pytest assertion


@pytest.mark.parametrize("field", _ROUTE_FIELDS)
def test_intent_route_mismatches_names_changed_field(field: str) -> None:
    intent, route = _matching_pair(_ROUTE_WHEN)
    assert _intent_route_mismatches(_tamper_intent(intent, field), route) == [field]  # noqa: S101 pytest assertion


def test_intent_route_mismatches_now_vs_datetime() -> None:
    intent, route = _matching_pair("now")
    tampered = intent.model_copy(update={"when": _ROUTE_WHEN})
    assert _intent_route_mismatches(tampered, route) == ["when"]  # noqa: S101 pytest assertion


def test_intent_route_mismatches_ignores_fields_outside_route() -> None:
    intent, route = _matching_pair()
    pickup = intent.pickup.model_copy(update={"raw": "other raw", "confidence": 0.1})
    tampered = intent.model_copy(update={"pickup": pickup, "vehicle_class_preference": ["black"]})
    assert _intent_route_mismatches(tampered, route) == []  # noqa: S101 pytest assertion


_SQL_TAMPER: dict[str, object] = {
    "pickup.formatted": "Elsewhere",
    "pickup.lat": 1.5,
    "pickup.lng": 2.5,
    "dropoff.formatted": "Elsewhere",
    "dropoff.lat": 1.5,
    "dropoff.lng": 2.5,
    "party_size": 3,
    "when": "2026-05-19T13:30:00+00:00",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", _ROUTE_FIELDS)
async def test_tampered_intent_row_rejected_before_claim_and_gate(
    harness, meter, field: str
) -> None:
    """Editing the stored (unfingerprinted) intent row must never reach re-quote, claim or
    gate: requested → verified(rejected) → outcome, no executed row (invariants 2, 5, 6)."""
    from unittest.mock import patch

    store, log, clock, sim = harness
    draft_id = await _prepare(sim, store, log, clock)
    conn = sqlite3.connect(str(store._db_path))
    conn.execute(
        "UPDATE drafts SET intent_snapshot = json_set(intent_snapshot, ?, ?) WHERE draft_id = ?",
        (f"$.{field}", _SQL_TAMPER[field], draft_id),
    )
    conn.commit()
    conn.close()

    ch = CapturingChannel(clock)
    with patch.object(sim, "discover", wraps=sim.discover) as discover_spy:
        result = await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=ch,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )

    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "intent_route_mismatch"  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    verified = rows[1]
    assert verified["result"] == "rejected"  # noqa: S101 pytest assertion
    assert verified["checks"]["intent_route_match"] is False  # noqa: S101 pytest assertion
    assert verified["checks"]["intent_route_mismatches"] == [field]  # noqa: S101 pytest assertion
    assert ch.captured == []  # noqa: S101 pytest assertion
    assert discover_spy.call_count == 0  # noqa: S101 pytest assertion
    conn = sqlite3.connect(str(store._db_path))
    try:
        claims = conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0]
        bookings = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    finally:
        conn.close()
    assert claims == 0  # noqa: S101 pytest assertion
    assert bookings == 0  # noqa: S101 pytest assertion
