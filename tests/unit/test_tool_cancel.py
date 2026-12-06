"""Unit tests for cancel_booking — spec §7 + CLAUDE.md inv. 2, 5, 6, 10, 11."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.policy.yaml_policy import YamlPolicy
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.cancel_policy import quote_for_status
from agentic_cab.core.ids import cancel_idempotency_key
from agentic_cab.core.ports import ConfirmationRequest, ConfirmationResult
from agentic_cab.core.types import (
    AppointmentOptionDetails,
    Booking,
    BookingStatus,
    CancelQuote,
    Draft,
    Money,
    Option,
    RideOptionDetails,
    RideRoute,
    RouteStop,
)
from agentic_cab.tools import cancel as cancel_module
from agentic_cab.tools.cancel import (
    CancelArgs,
    _cancel_fingerprint,
    _CancelSubject,
    cancel_booking,
    cancel_summary,
)
from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
from agentic_cab.tools.discover import discover_options
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from tests._fakes import ALLOW_ALL, LogFailingOnExecuted, approve, seed_stops


@pytest.fixture
def harness(tmp_path: Path):
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    return store, log, clock, sim


async def _book(
    sim: UberSimAdapter,
    store: SqliteStateStore,
    log: JSONLActionLog,
    clock: FrozenClock,
    meter,
) -> str:
    """Helper: discover → prepare → confirm → return booking_id."""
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
    draft_id = p_result["draft_id"]
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    c_result = await confirm_booking(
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
    assert c_result["status"] == "confirmed"  # noqa: S101 pytest assertion
    return c_result["booking_id"]


@pytest.mark.asyncio
async def test_cancel_happy_path_emits_four_rows(harness, meter) -> None:
    """book → cancel → assert exactly requested → verified(ok) → executed → outcome(cancelled)."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    ch = ScriptedConfirmationChannel(script=[{"match": "Cancel", "action": "approve"}], clock=clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    action_id = result["action_id"]
    rows = [r for r in log.read("S") if r["action_id"] == action_id]
    assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_verified_row_records_approver_id_and_channel(harness, meter) -> None:
    """The gate's approver identity and channel land on the cancel verified row."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    ch = ScriptedConfirmationChannel(script=[{"match": "Cancel", "action": "approve"}], clock=clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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


@pytest.mark.asyncio
async def test_cancel_declined_emits_three_rows_no_executed(harness, meter) -> None:
    """Scripted channel returns approved=False → no executed row, outcome:status='rejected'."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    ch = ScriptedConfirmationChannel(script=[{"match": "Cancel", "action": "decline"}], clock=clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
async def test_cancel_unknown_booking(harness, meter) -> None:
    """outcome:status='rejected', reason='unknown booking'. No gate invocation."""
    store, log, clock, sim = harness

    call_count = 0

    class SpyChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            nonlocal call_count
            call_count += 1
            return approve(req, clock)

    result = await cancel_booking(
        CancelArgs(booking_id="nonexistent-booking"),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=SpyChannel(),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert "unknown" in result["reason"].lower()  # noqa: S101 pytest assertion
    assert call_count == 0, "gate must NOT be invoked for unknown booking"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_already_cancelled_short_circuits(harness, meter) -> None:
    """A booking already in 'cancelled' state → outcome:status='rejected'. No gate."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    # Cancel once (gate approves)
    ch = ScriptedConfirmationChannel(script=[{"match": "Cancel", "action": "approve"}], clock=clock)
    r1 = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert r1["status"] == "cancelled"  # noqa: S101 pytest assertion

    call_count = 0

    class CountingChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            nonlocal call_count
            call_count += 1
            return approve(req, clock)

    # Cancel again — already cancelled, must short-circuit without gate
    r2 = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=CountingChannel(),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
    )
    assert r2["status"] == "rejected"  # noqa: S101 pytest assertion
    assert "already cancelled" in r2["reason"].lower()  # noqa: S101 pytest assertion
    assert call_count == 0, "gate must NOT be invoked for already-cancelled booking"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_idempotency_replay(harness, meter) -> None:
    """Two cancel calls with the same key_factory → second recalls, gate NOT re-invoked."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    invoke_count = 0

    class OnceChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            nonlocal invoke_count
            invoke_count += 1
            if invoke_count > 1:
                raise AssertionError("gate invoked more than once — idempotency replay broken")
            return approve(req, clock, approver="scripted")

    def fixed_key(booking_id: str, fee_cents: int, status_at_quote: str) -> str:
        return "K-CANCEL-FIXED"

    ch = OnceChannel()

    r1 = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
        key_factory=fixed_key,
    )
    assert r1["status"] == "cancelled"  # noqa: S101 pytest assertion

    r2 = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
        key_factory=fixed_key,
    )
    assert r2["status"] == "cancelled"  # noqa: S101 pytest assertion
    # The second action's executed row must carry replayed=True
    rows = [
        r for r in log.read("S") if r["action_id"] == r2["action_id"] and r["kind"] == "executed"
    ]
    assert len(rows) == 1  # noqa: S101 pytest assertion
    assert rows[0].get("replayed") is True  # noqa: S101 pytest assertion
    assert invoke_count == 1, "gate must only be invoked once"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_request_uses_subject_kind_booking(harness, meter) -> None:
    """cancel_booking must emit subject_kind='booking' and subject_id=booking_id on the gate."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    captured: list[ConfirmationRequest] = []

    class CapturingChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            captured.append(req)
            return approve(req, clock)

    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert len(captured) == 1  # noqa: S101 pytest assertion
    req = captured[0]
    assert req.subject_kind == "booking"  # noqa: S101 pytest assertion
    assert req.subject_id == booking_id  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_idempotency_key_is_deterministic_in_tool_path(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    """Key determinism in the cancel tool path: same inputs → same key, key logged, gate once.

    What this test proves:
    - The intent-bound key is deterministic: same (booking_id, fee_cents, status_at_quote)
      always produces the same sha256 hex digest.
    - The executed row carries the idempotency_key field (tool wires the key into the log).
    - The gate is invoked exactly once (OnceApproveChannel raises on a second call).

    What this test does NOT prove (impossible at T27 scope):
    - The full recall short-circuit path.  After a successful cancel the booking transitions
      to "cancelled", so a second cancel derives a DIFFERENT key (status_at_quote changed)
      and hits the status-guard rather than the recall branch.  True in-flight retry replay
      requires the "in_progress" claim status from T30 (restart-survival semantics).
      See docs/FOLLOWUPS.md — "Restart-survival semantics for claim_or_recall".
    """
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    booking = store.get_booking(booking_id)
    assert booking is not None  # noqa: S101 pytest assertion
    status_at_quote = booking.status

    # Quote the fee before the cancel so we can independently derive the expected key.
    quote_before_cancel = await sim.quote_cancel_fee(booking)
    assert isinstance(quote_before_cancel, CancelQuote)  # noqa: S101 pytest assertion
    fee_before_cancel = quote_before_cancel.fee
    expected_key = cancel_idempotency_key(
        booking_id, fee_before_cancel.amount_cents, status_at_quote
    )

    # First (and only) cancel: gate approves once, key captured via spy_factory.
    invoke_count = 0

    class OnceApproveChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            nonlocal invoke_count
            invoke_count += 1
            if invoke_count > 1:
                raise AssertionError("gate invoked more than once — idempotency replay broken")
            return approve(req, clock, approver="scripted")

    captured_keys: list[str] = []

    def spy_factory(bid: str, fee_cents: int, status: str) -> str:
        k = cancel_idempotency_key(bid, fee_cents, status)
        captured_keys.append(k)
        return k

    r1 = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=OnceApproveChannel(),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
        key_factory=spy_factory,
    )
    assert r1["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert len(captured_keys) == 1  # noqa: S101 pytest assertion
    key_first_call = captured_keys[0]

    # The executed row must carry the idempotency_key field.
    exec_rows_1 = [
        r for r in log.read("S") if r["action_id"] == r1["action_id"] and r["kind"] == "executed"
    ]
    assert len(exec_rows_1) == 1  # noqa: S101 pytest assertion
    assert exec_rows_1[0].get("idempotency_key"), "executed row must carry idempotency_key"  # noqa: S101 pytest assertion

    # Key-determinism: same (booking_id, fee_cents, status_at_quote) → same key, always.
    key_a = cancel_idempotency_key(booking_id, fee_before_cancel.amount_cents, status_at_quote)
    key_b = cancel_idempotency_key(booking_id, fee_before_cancel.amount_cents, status_at_quote)
    assert key_a == key_b, "same inputs must produce same idempotency key"  # noqa: S101 pytest assertion
    assert key_a == key_first_call, "key_factory output and direct derivation must match"  # noqa: S101 pytest assertion
    assert key_a == expected_key, "pre-computed expected key must match actual key used"  # noqa: S101 pytest assertion

    # Different fee → different key (different intent → different key, no accidental collision).
    key_different_fee = cancel_idempotency_key(
        booking_id, fee_before_cancel.amount_cents + 1, status_at_quote
    )
    assert key_different_fee != key_a  # noqa: S101 pytest assertion

    # Different status → different key.
    key_different_status = cancel_idempotency_key(
        booking_id, fee_before_cancel.amount_cents, "pending"
    )
    assert key_different_status != key_a  # noqa: S101 pytest assertion

    assert invoke_count == 1, "gate must only be invoked once across the full cancel"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_fee_in_gate_summary(harness, meter) -> None:
    """Spy channel captures req.summary; assert it contains the fee from the cancel policy."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    captured_summary: list[str] = []

    class CapturingChannel:
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            captured_summary.append(req.summary)
            return approve(req, clock)

    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert len(captured_summary) == 1  # noqa: S101 pytest assertion

    # Booking status at quote time is "requested" → the shared policy quotes $0.00
    expected = quote_for_status(booking_id, BookingStatus.REQUESTED)
    assert isinstance(expected, CancelQuote)  # noqa: S101 pytest assertion
    c = expected.fee.amount_cents
    fee_str = f"${c // 100}.{c % 100:02d}"
    summary = captured_summary[0]
    assert fee_str in summary, f"Expected fee {fee_str!r} in summary {summary!r}"  # noqa: S101 pytest assertion


class _SpyChannel:
    """Approves every request, records it; `calls` counts gate invocations."""

    def __init__(self, clock: FrozenClock) -> None:
        self._clock = clock
        self.requests: list[ConfirmationRequest] = []

    @property
    def calls(self) -> int:
        return len(self.requests)

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.requests.append(req)
        return approve(req, self._clock)


def _set_status(store: SqliteStateStore, booking_id: str, status: BookingStatus) -> None:
    booking = store.get_booking(booking_id)
    assert booking is not None  # noqa: S101 pytest assertion
    store.put_booking(booking.model_copy(update={"status": status}))


@pytest.mark.asyncio
async def test_cancel_in_progress_rejects_without_raising(harness, meter) -> None:
    """A NotCancellable quote rejects before the gate and closes the action in the log."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    _set_status(store, booking_id, BookingStatus.IN_PROGRESS)

    ch = _SpyChannel(clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert "in_progress" in result["reason"]  # noqa: S101 pytest assertion
    assert "BookingStatus" not in result["reason"]  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["result"] == "rejected"  # noqa: S101 pytest assertion
    assert rows[2]["status"] == "rejected"  # noqa: S101 pytest assertion
    assert ch.calls == 0, "gate must NOT be invoked for a ride in progress"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_key_and_gate_bind_quote(harness, meter) -> None:
    """The key and the gate bind (booking_id, fee_cents, status_at_quote) from the quote."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    _set_status(store, booking_id, BookingStatus.DRIVER_ARRIVING)

    key_args: list[tuple[str, int, str]] = []

    def spy_factory(bid: str, fee_cents: int, status: str) -> str:
        key_args.append((bid, fee_cents, status))
        return cancel_idempotency_key(bid, fee_cents, status)

    ch = _SpyChannel(clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
        key_factory=spy_factory,
    )
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert key_args == [(booking_id, 500, "driver_arriving")]  # noqa: S101 pytest assertion
    assert type(key_args[0][2]) is str, "status_at_quote must be passed as a plain str"  # noqa: S101 pytest assertion
    assert ch.calls == 1  # noqa: S101 pytest assertion
    assert ch.requests[0].displayed_price == Money(amount_cents=500, currency="USD")  # noqa: S101 pytest assertion
    # The fingerprint binds the fee and the status the approver saw.
    assert ch.requests[0].fingerprint == _cancel_fingerprint(booking_id, 500, "driver_arriving")  # noqa: S101 pytest assertion
    assert ch.requests[0].summary.splitlines()[-1] == "Fee: $5.00 USD"  # noqa: S101 pytest assertion
    verified = next(
        r
        for r in log.read("S")
        if r["action_id"] == result["action_id"] and r["kind"] == "verified"
    )
    evidence = verified["checks"]["confirmation"]["evidence"]
    assert evidence["displayed_price"] == {"amount_cents": 500, "currency": "USD"}  # noqa: S101 pytest assertion
    assert evidence["option_fingerprint"] == ch.requests[0].fingerprint  # noqa: S101 pytest assertion
    assert verified["checks"]["approval_fingerprint_match"] is True  # noqa: S101 pytest assertion


class _ApproveAfterStatusMove:
    """Approves, but first moves the stored booking on (a track from another session)."""

    def __init__(self, clock: FrozenClock, store: SqliteStateStore, to: BookingStatus) -> None:
        self._clock = clock
        self._store = store
        self._to = to

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        _set_status(self._store, req.subject_id, self._to)
        return approve(req, self._clock)


@pytest.mark.asyncio
async def test_cancel_quote_change_during_gate_aborts_before_provider(harness, meter) -> None:
    """User approved $0.00 at `matched`; the ride moved to `driver_arriving` ($5.00) while
    the gate was open. The re-quote after approval must abort before provider.cancel."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    _set_status(store, booking_id, BookingStatus.MATCHED)

    cancel_calls: list[str] = []
    real_cancel = sim.cancel

    async def spy_cancel(booking: Booking, idempotency_key: str) -> Booking:
        cancel_calls.append(booking.booking_id)
        return await real_cancel(booking, idempotency_key=idempotency_key)

    sim.cancel = spy_cancel  # type: ignore[method-assign]
    used_keys: list[str] = []

    def spy_factory(bid: str, fee_cents: int, status: str) -> str:
        used_keys.append(cancel_idempotency_key(bid, fee_cents, status))
        return used_keys[-1]

    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=_ApproveAfterStatusMove(clock, store, BookingStatus.DRIVER_ARRIVING),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
        key_factory=spy_factory,
    )

    assert cancel_calls == []  # noqa: S101 pytest assertion
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "quote changed"  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    verified = rows[1]
    assert verified["result"] == "rejected"  # noqa: S101 pytest assertion
    assert verified["reason"] == "quote changed"  # noqa: S101 pytest assertion
    assert verified["checks"]["requote"] == {  # noqa: S101 pytest assertion
        "fee_cents": 500,
        "status": "driver_arriving",
    }
    stored = store.get_booking(booking_id)
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.DRIVER_ARRIVING  # noqa: S101 pytest assertion
    # The claim is released, as on a decline: the same intent can be retried.
    assert store.claim_or_recall(used_keys[0], scope="cancel").status == "new"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_executed_fingerprint_comes_from_the_reread_state(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    """With the re-quote check stubbed to pass, a status move while the gate was open still
    fails the approval check: the executed fingerprint is built from the re-read booking's
    own quote, not from what the approver was shown."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    _set_status(store, booking_id, BookingStatus.MATCHED)

    async def lenient_recheck(
        provider: UberSimAdapter,
        store: SqliteStateStore,
        booking_id: str,
        fee_cents: int,
        status_at_quote: str,
    ) -> _CancelSubject:
        booking = store.get_booking(booking_id)
        assert booking is not None  # noqa: S101 pytest assertion
        requote = await provider.quote_cancel_fee(booking)
        assert isinstance(requote, CancelQuote)  # noqa: S101 pytest assertion
        return _CancelSubject(booking, requote.fee.amount_cents, requote.status_at_quote.value)

    monkeypatch.setattr(cancel_module, "_reread_and_requote", lenient_recheck)
    used_keys: list[str] = []

    def spy_factory(bid: str, fee_cents: int, status: str) -> str:
        used_keys.append(cancel_idempotency_key(bid, fee_cents, status))
        return used_keys[-1]

    with patch.object(sim, "cancel", wraps=sim.cancel) as provider_cancel:
        result = await cancel_booking(
            CancelArgs(booking_id=booking_id),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=_ApproveAfterStatusMove(clock, store, BookingStatus.DRIVER_ARRIVING),
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T2",
            key_factory=spy_factory,
        )

    assert provider_cancel.call_count == 0  # noqa: S101 pytest assertion
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "approval mismatch"  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["result"] == "rejected"  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["approval_check"]["fingerprint_match"] is False  # noqa: S101 pytest assertion
    # The key still binds what was quoted before the gate, and the claim is released.
    assert used_keys == [cancel_idempotency_key(booking_id, 0, "matched")]  # noqa: S101 pytest assertion
    assert store.claim_or_recall(used_keys[0], scope="cancel").status == "new"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_booking_gone_after_gate_rejects_and_releases_claim(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    reads = [store.get_booking(booking_id), None]
    monkeypatch.setattr(store, "get_booking", lambda _bid: reads.pop(0))

    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=_SpyChannel(clock),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
    )

    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "quote changed"  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["requote"] == {"booking_found": False}  # noqa: S101 pytest assertion
    key = cancel_idempotency_key(booking_id, 0, "requested")
    assert store.claim_or_recall(key, scope="cancel").status == "new"  # noqa: S101 pytest assertion


async def _cancel(harness, meter, booking_id: str, channel) -> dict:
    store, log, clock, sim = harness
    return await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=channel,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
    )


@pytest.mark.asyncio
async def test_cancel_still_prompts_under_a_policy_that_denies_every_ride(harness, meter) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    channel = _SpyChannel(clock)
    policy = YamlPolicy(
        {
            "policy_id": "no-rides",
            "version": 1,
            "currency": "USD",
            "rules": {"ride_spend_cap": {"max_cents": 0}},
        }
    )

    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
        provider=sim,
        store=store,
        log=log,
        policy=policy,
        channel=channel,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T2",
    )

    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert channel.calls == 1  # noqa: S101 pytest assertion
    [verified] = [r for r in _cancel_rows(log) if r["kind"] == "verified"]
    assert verified["policy_id"] == "no-rides"  # noqa: S101 pytest assertion
    assert verified["checks"]["policy"] == {"decision": "allow", "reasons": []}  # noqa: S101 pytest assertion


def _cancel_rows(log: JSONLActionLog) -> list[dict]:
    return [r for r in log.read("S") if r["tool"] == "cancel_booking"]


@pytest.mark.asyncio
@pytest.mark.parametrize("good_quotes", [0, 1], ids=["first quote", "re-quote after approval"])
async def test_cancel_quote_exception_closes_the_action(
    harness, monkeypatch: pytest.MonkeyPatch, meter, good_quotes: int
) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    real_quote = sim.quote_cancel_fee
    quotes = 0

    async def failing_quote(booking: Booking) -> object:
        nonlocal quotes
        quotes += 1
        if quotes > good_quotes:
            raise RuntimeError("12 Elm St")
        return await real_quote(booking)

    monkeypatch.setattr(sim, "quote_cancel_fee", failing_quote)

    with pytest.raises(RuntimeError, match="12 Elm St"):
        await _cancel(harness, meter, booking_id, _SpyChannel(clock))

    rows = _cancel_rows(log)
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == "RuntimeError"  # type only, never the text (inv. 8)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("raises_in", ["provider", "store"])
async def test_cancel_failure_after_approval_logs_only_the_exception_type(
    harness, monkeypatch: pytest.MonkeyPatch, meter, raises_in: str
) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("12 Elm St")

    def sync_boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("12 Elm St")

    if raises_in == "provider":
        monkeypatch.setattr(sim, "cancel", boom)
    else:
        monkeypatch.setattr(store, "put_booking", sync_boom)

    with pytest.raises(RuntimeError, match="12 Elm St"):
        await _cancel(harness, meter, booking_id, _SpyChannel(clock))

    rows = _cancel_rows(log)
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[2]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[2]["error"] == "RuntimeError"  # noqa: S101 pytest assertion
    assert "12 Elm St" not in log._path("S").read_text()  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_concurrent_cancel_returns_in_progress_without_prompt_or_provider_call(
    harness, meter
) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    gate_open = asyncio.Event()
    answer = asyncio.Event()

    class HeldChannel(_SpyChannel):
        async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
            gate_open.set()
            await answer.wait()
            return await super().request(req)

    second_channel = _SpyChannel(clock)
    with patch.object(sim, "cancel", wraps=sim.cancel) as provider_cancel:
        first = asyncio.create_task(_cancel(harness, meter, booking_id, HeldChannel(clock)))
        await gate_open.wait()
        second = await _cancel(harness, meter, booking_id, second_channel)
        assert provider_cancel.call_count == 0  # noqa: S101 pytest assertion
        answer.set()
        first_result = await first

    assert second["status"] == "in_progress"  # noqa: S101 pytest assertion
    assert second_channel.calls == 0  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == second["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert rows[1]["result"] == "rejected"  # noqa: S101 pytest assertion
    assert first_result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert provider_cancel.call_count == 1  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_retry_after_provider_cancel_exception_prompts_again(
    harness, monkeypatch: pytest.MonkeyPatch, meter
) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    channel = _SpyChannel(clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("cancel exploded")

    with monkeypatch.context() as m:
        m.setattr(sim, "cancel", boom)
        with pytest.raises(RuntimeError, match="cancel exploded"):
            await _cancel(harness, meter, booking_id, channel)
    result = await _cancel(harness, meter, booking_id, channel)

    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert channel.calls == 2  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("unfinished_claim", [False, True])
async def test_already_cancelled_is_the_answer_every_time(
    harness, meter, *, unfinished_claim: bool
) -> None:
    """The rejection comes before the in_progress check, and frees only its own claim."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    _set_status(store, booking_id, BookingStatus.CANCELLED)
    key = cancel_idempotency_key(booking_id, 0, "cancelled")
    if unfinished_claim:
        store.claim_or_recall(key, scope="cancel")

    for _ in range(3):
        result = await _cancel(harness, meter, booking_id, _SpyChannel(clock))
        assert result["status"] == "rejected"  # noqa: S101 pytest assertion
        assert result["reason"] == "already cancelled"  # noqa: S101 pytest assertion

    expected = "in_progress" if unfinished_claim else "new"
    assert store.claim_or_recall(key, scope="cancel").status == expected  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancelled_booking_is_saved_before_the_executed_row(
    harness, tmp_path: Path, meter
) -> None:
    """The provider has cancelled: a log failure must not leave the stored ride active."""
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)

    with pytest.raises(OSError, match="disk full"):
        await cancel_booking(
            CancelArgs(booking_id=booking_id),
            provider=sim,
            store=store,
            log=LogFailingOnExecuted(log_dir=tmp_path / "logs"),
            policy=ALLOW_ALL,
            channel=_SpyChannel(clock),
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T2",
        )

    stored = store.get_booking(booking_id)
    assert stored is not None  # noqa: S101 pytest assertion
    assert stored.status is BookingStatus.CANCELLED  # noqa: S101 pytest assertion


# The REQUESTED, MATCHED, CANCELLED and FAILED digests were computed from the
# pre-typed-quote implementation (plain-str status) and must stay byte-identical
# (invariant 5). The DRIVER_ARRIVING entry pins new behaviour (a status with no
# pre-typed-quote equivalent). The key and the gate fingerprint stay bound to
# (booking_id, fee_cents, status_at_quote).
_PINNED: dict[BookingStatus, tuple[int, str, str | None]] = {
    BookingStatus.REQUESTED: (
        0,
        "a544ea2f823f3b5fcb1afe90b698a5ab90522e2b67461ff819f5b84b89a8e24e",
        "ff8cce8dd523e4a7d08a4fc1c11e09d64fd9cb7fe36988a061d63d609aa25471",
    ),
    BookingStatus.MATCHED: (
        0,
        "70a00a8686fb6ec42d3a21b23d877f5c6d85c7cc1c20dbfc1f05504bcd6795c9",
        "072f20bd0c5c1824b7cc55817161133e07980ddae086fb8ba027053488aa941e",
    ),
    BookingStatus.DRIVER_ARRIVING: (
        500,
        "7c2873e4da7e5b20057c20fef660bf99a38917a2fe0c3fb29b932a5d305efa0b",
        "ab2d4e4a5b9d9658b9999b60e3adb0db20caba9388387aa98b6df2a23da840fd",
    ),
    # Terminal: rejected before the gate, so no fingerprint; key derived with fee_cents=0.
    BookingStatus.CANCELLED: (
        0,
        "36394112d52f3e4671eb4457b7a716acd2c90e333837c3f3facbb910e0b037ec",
        None,
    ),
    BookingStatus.FAILED: (
        0,
        "df89e755936f0b80fc878569e905c4c7107c6e341ca61e559733eca124d95fc8",
        None,
    ),
}


@pytest.mark.parametrize("status", list(_PINNED))
@pytest.mark.asyncio
async def test_cancel_key_and_fingerprint_are_byte_identical(
    tmp_path: Path, meter, status: BookingStatus
) -> None:
    store = SqliteStateStore(db_path=tmp_path / "pin.db")
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    option = _cancel_option()
    store.put_draft(
        Draft(
            draft_id="D-pin",
            option_snapshot=option,
            fingerprint="f" * 64,
            created_at=clock.now(),
            expires_at=clock.now(),
        )
    )
    store.put_booking(
        Booking(
            booking_id="bk-pin",
            draft_id="D-pin",
            status=status,
            provider="uber-sim",
            summary=option,
        )
    )
    fee_cents, golden_key, golden_fp = _PINNED[status]

    used_keys: list[str] = []

    def spy_factory(bid: str, fee: int, st: str) -> str:
        assert (bid, fee, st) == ("bk-pin", fee_cents, status.value)  # noqa: S101 pytest assertion
        used_keys.append(cancel_idempotency_key(bid, fee, st))
        return used_keys[-1]

    ch = _SpyChannel(clock)
    await cancel_booking(
        CancelArgs(booking_id="bk-pin"),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=ch,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
        key_factory=spy_factory,
    )
    assert used_keys == [golden_key]  # noqa: S101 pytest assertion
    if golden_fp is None:
        assert ch.calls == 0  # noqa: S101 pytest assertion
    else:
        assert [r.fingerprint for r in ch.requests] == [golden_fp]  # noqa: S101 pytest assertion


class _CapturingApprover:
    """Approves every request and records it."""

    def __init__(self, clock: FrozenClock) -> None:
        self._clock = clock
        self.requests: list[ConfirmationRequest] = []

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.requests.append(req)
        return approve(req, self._clock)


@pytest.mark.asyncio
async def test_cancel_gate_summary_shows_route_from_booking_snapshot(harness, meter) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    booking = store.get_booking(booking_id)
    assert booking is not None  # noqa: S101 pytest assertion
    quote = await sim.quote_cancel_fee(booking)
    assert isinstance(quote, CancelQuote)  # noqa: S101 pytest assertion
    fee = quote.fee

    ch = _CapturingApprover(clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert len(ch.requests) == 1  # noqa: S101 pytest assertion
    summary = ch.requests[0].summary
    assert summary == cancel_summary(booking.summary, fee)  # noqa: S101 pytest assertion
    lines = summary.splitlines()
    for label in ("Pickup:", "Dropoff:", "Pickup time:", "Party size:"):
        assert any(line.startswith(label) for line in lines), label  # noqa: S101 pytest assertion
    assert lines[-1] == "Fee: $0.00 USD"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_cancel_without_route_still_prompts_and_cancels(harness, meter) -> None:
    store, log, clock, sim = harness
    booking_id = await _book(sim, store, log, clock, meter)
    booking = store.get_booking(booking_id)
    assert booking is not None  # noqa: S101 pytest assertion
    assert isinstance(booking.summary.details, RideOptionDetails)  # noqa: S101 pytest assertion
    legacy_summary = booking.summary.model_copy(
        update={"details": booking.summary.details.model_copy(update={"route": None})}
    )
    store.put_booking(booking.model_copy(update={"summary": legacy_summary}))

    ch = _CapturingApprover(clock)
    result = await cancel_booking(
        CancelArgs(booking_id=booking_id),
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
    assert result["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert len(ch.requests) == 1  # noqa: S101 pytest assertion
    lines = ch.requests[0].summary.splitlines()
    assert "Route: unavailable" in lines  # noqa: S101 pytest assertion
    assert not any(line.startswith("Pickup:") for line in lines)  # noqa: S101 pytest assertion
    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion


_FEE = Money(amount_cents=1505, currency="USD")


def _cancel_option(
    *,
    title: str = "UberX — ~5 min",
    pickup: str = "1 Market St, San Francisco",
    dropoff: str = "SFO Terminal 2",
    when: str | datetime = "now",
) -> Option:
    return Option(
        option_id="opt-cancel-golden",
        provider="uber-sim",
        title=title,
        price=Money(amount_cents=2000, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(
            vehicle_class="uberx",
            capacity=4,
            route=RideRoute(
                pickup=RouteStop(formatted=pickup, lat=37.79, lng=-122.39),
                dropoff=RouteStop(formatted=dropoff, lat=37.6164, lng=-122.3853),
                when=when,  # type: ignore[arg-type]
                party_size=2,
            ),
        ),
        expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
    )


def test_cancel_summary_golden_with_route() -> None:
    """Snapshot of the exact text the human approves a cancel on."""
    assert cancel_summary(_cancel_option(), _FEE) == (  # noqa: S101 pytest assertion
        "Cancel UberX — ~5 min?\n"
        "Pickup: 1 Market St, San Francisco (37.79000, -122.39000)\n"
        "Dropoff: SFO Terminal 2 (37.61640, -122.38530)\n"
        "Pickup time: now\n"
        "Party size: 2\n"
        "Fee: $15.05 USD"
    )


def test_cancel_summary_scheduled_pickup_time() -> None:
    opt = _cancel_option(when=datetime(2026, 5, 19, 12, 30, tzinfo=UTC))
    lines = cancel_summary(opt, _FEE).splitlines()
    assert lines[3] == "Pickup time: 2026-05-19 12:30 UTC"  # noqa: S101 pytest assertion


_NO_ROUTE_SUMMARY = "Cancel UberX — ~5 min?\nRoute: unavailable\nFee: $15.05 USD"


def test_cancel_summary_ride_without_route_says_route_unavailable() -> None:
    opt = _cancel_option()
    legacy = opt.model_copy(
        update={"details": RideOptionDetails(vehicle_class="uberx", capacity=4, route=None)}
    )
    summary = cancel_summary(legacy, _FEE)
    assert summary == _NO_ROUTE_SUMMARY  # noqa: S101 pytest assertion
    assert "Pickup:" not in summary  # noqa: S101 pytest assertion


def test_cancel_summary_non_ride_details_says_route_unavailable() -> None:
    opt = _cancel_option().model_copy(
        update={
            "details": AppointmentOptionDetails(
                clinic="Clinic", slot_at=datetime(2026, 5, 20, 9, 0, tzinfo=UTC), specialty="GP"
            )
        }
    )
    assert cancel_summary(opt, _FEE) == _NO_ROUTE_SUMMARY  # noqa: S101 pytest assertion


_CANCEL_LABELS = ("Pickup:", "Dropoff:", "Pickup time:", "Party size:", "Fee:")


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n", chr(0x2028), "\x85", "\x0b", "\x1e"])
def test_cancel_summary_cannot_be_split_by_injected_text(sep: str) -> None:
    """Model-reachable strings cannot forge a labelled line (prompt-injection guard)."""
    evil = f"Somewhere{sep}Pickup: Evil{sep}Fee: $0.00 USD"
    opt = _cancel_option(
        title=f"UberX{sep}Fee: $0.00 USD{sep}Pickup: Evil", pickup=evil, dropoff=evil
    )
    lines = cancel_summary(opt, _FEE).splitlines()
    assert len(lines) == 6  # noqa: S101 pytest assertion
    assert lines[0].startswith("Cancel UberX")  # noqa: S101 pytest assertion
    for label, line in zip(_CANCEL_LABELS, lines[1:], strict=True):
        assert line.startswith(label)  # noqa: S101 pytest assertion
    for label in _CANCEL_LABELS:
        assert sum(line.startswith(label) for line in lines) == 1  # noqa: S101 pytest assertion
    assert lines[-1] == "Fee: $15.05 USD"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("sep", ["\n", chr(0x2028)])
def test_cancel_summary_no_route_cannot_be_split_by_injected_title(sep: str) -> None:
    opt = _cancel_option(title=f"UberX{sep}Fee: $0.00 USD{sep}Route: fine").model_copy(
        update={"details": RideOptionDetails(vehicle_class="uberx", capacity=4, route=None)}
    )
    lines = cancel_summary(opt, _FEE).splitlines()
    assert len(lines) == 3  # noqa: S101 pytest assertion
    assert lines[1:] == ["Route: unavailable", "Fee: $15.05 USD"]  # noqa: S101 pytest assertion
