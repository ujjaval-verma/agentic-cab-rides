"""Unit tests for tools/gated.py: the action recorder (CLAUDE.md inv. 6)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.adapters.uber_sim.surge import SurgeCurve
from agentic_cab.core.fingerprint import fingerprint, presented_payload_hash
from agentic_cab.core.ports import (
    ActionLog,
    CancelPolicyRequest,
    ClaimResult,
    ConfirmationChannel,
    ConfirmationRequest,
    ConfirmationResult,
    CostMeter,
    PolicyDecision,
    PolicyReason,
)
from agentic_cab.core.types import Booking, ConfirmationDetails, Draft, Money
from agentic_cab.tools.cancel import CancelArgs, cancel_booking
from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
from agentic_cab.tools.discover import discover_options
from agentic_cab.tools.gated import ActionRecorder, GatedAction, Rejection, run_gated
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from tests._fakes import ALLOW_ALL, CapturingChannel, StubPolicy, approve, seed_stops


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))


@pytest.fixture
def log(tmp_path: Path) -> JSONLActionLog:
    return JSONLActionLog(log_dir=tmp_path / "logs")


def _recorder(log: ActionLog, clock: FrozenClock, meter: CostMeter) -> ActionRecorder:
    return ActionRecorder(
        tool="confirm_booking",
        args={"draft_id": "D"},
        policy=ALLOW_ALL.ref,
        log=log,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )


@pytest.mark.parametrize("error", [RuntimeError("12 Elm St"), asyncio.CancelledError()])
def test_recorder_closes_the_action_when_the_block_raises(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter, error: BaseException
) -> None:
    with pytest.raises(type(error)), _recorder(log, clock, meter):
        raise error

    rows = log.read("S")
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert len({r["action_id"] for r in rows}) == 1  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == type(error).__name__  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_run_gated_never_releases_a_claim_another_call_created(
    tmp_path: Path, clock: FrozenClock, meter: CostMeter
) -> None:
    """Not even when the in_progress path itself raises."""

    class LogFailingOnVerified(JSONLActionLog):
        def emit(self, row: dict[str, Any]) -> None:
            if row["kind"] == "verified":
                raise OSError("disk full")
            super().emit(row)

    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    store.claim_or_recall("K", scope="confirm")
    channel = CapturingChannel(clock)

    async def execute(_subject: str, _key: str) -> Booking:
        raise AssertionError("the provider must not be called")

    action = GatedAction(
        scope="confirm",
        key="K",
        provider_name="uber-sim",
        checks={},
        policy_request=lambda: CancelPolicyRequest(booking_id="B"),
        gate=ConfirmationRequest(
            subject_id="D",
            subject_kind="draft",
            summary="Confirm?",
            fingerprint="f",
            displayed_price=Money(amount_cents=1500, currency="USD"),
            expires_at=clock.now(),
        ),
        subject="D",
        execute=execute,
        done_status="confirmed",
        fingerprint_of=lambda _subject: "f",
    )

    with (
        _recorder(LogFailingOnVerified(log_dir=tmp_path), clock, meter) as recorder,
        pytest.raises(OSError, match="disk full"),
    ):
        await run_gated(
            action,
            recorder=recorder,
            store=store,
            policy=ALLOW_ALL,
            channel=channel,
            clock=clock,
        )

    assert channel.captured == []  # noqa: S101 pytest assertion
    assert store.claim_or_recall("K", scope="confirm").status == "in_progress"  # noqa: S101 pytest assertion


async def _prepare(
    sim: UberSimAdapter, store: SqliteStateStore, log: ActionLog, clock: FrozenClock
) -> Draft:
    geocodes = GeocodeLedger()
    discovered = await discover_options(
        seed_stops(geocodes),
        provider=sim,
        ledger=geocodes,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    draft = await sim.prepare(discovered["options"][0]["option_id"])
    store.put_draft(draft)
    return draft


def _assert_every_verified_row_names_the_policy(log: ActionLog, *, count: int) -> None:
    ref = ALLOW_ALL.ref
    rows = [r for r in log.read("S") if r["kind"] == "verified"]
    stamps = [(r.get("policy_id"), r.get("policy_version"), r.get("policy_hash")) for r in rows]
    assert stamps == [(ref.policy_id, ref.version, ref.content_hash)] * count  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_every_confirm_verified_row_names_the_policy(
    tmp_path: Path,
    log: JSONLActionLog,
    clock: FrozenClock,
    meter: CostMeter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    surging = UberSimAdapter(
        clock=clock,
        rng_seed=1,
        surge_curve=SurgeCurve(
            base_multiplier=Decimal("3"),
            peak_multiplier=Decimal("3"),
            peak_start=clock.now(),
            peak_duration_min=1,
        ),
    )
    draft_id = (await _prepare(sim, store, log, clock)).draft_id
    approve = CapturingChannel(clock)
    decline = ScriptedConfirmationChannel(
        script=[{"match": "UberX", "action": "decline"}], clock=clock
    )

    async def confirm(
        draft_id: str,
        provider: UberSimAdapter = sim,
        channel: ConfirmationChannel = approve,
    ) -> str:
        result = await confirm_booking(
            ConfirmArgs(draft_id=draft_id),
            provider=provider,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=channel,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )
        return result["status"]

    assert await confirm("unknown") == "rejected"  # noqa: S101 pytest assertion
    assert await confirm(draft_id, provider=surging) == "price_changed"  # noqa: S101 pytest assertion
    assert await confirm(draft_id, channel=decline) == "rejected"  # noqa: S101 pytest assertion
    with monkeypatch.context() as m:
        claim = ClaimResult(status="in_progress")
        m.setattr(store, "claim_or_recall", lambda *_args, **_kwargs: claim)
        assert await confirm(draft_id) == "in_progress"  # noqa: S101 pytest assertion
    with monkeypatch.context() as m:  # as if the process died before closing the draft
        m.setattr(store, "consume_draft", lambda *_args, **_kwargs: True)
        m.setattr(store, "set_booking_intent_hash", lambda *_args: None)
        assert await confirm(draft_id) == "confirmed"  # noqa: S101 pytest assertion
    assert await confirm(draft_id) == "confirmed"  # a replay  # noqa: S101 pytest assertion
    assert await confirm(draft_id) == "duplicate_intent"  # noqa: S101 pytest assertion

    assert len(approve.captured) == 1  # noqa: S101 pytest assertion
    _assert_every_verified_row_names_the_policy(log, count=7)


@pytest.mark.asyncio
async def test_every_cancel_verified_row_names_the_policy(
    tmp_path: Path, log: JSONLActionLog, clock: FrozenClock, meter: CostMeter
) -> None:
    store = SqliteStateStore(db_path=tmp_path / "s.db")
    store.apply_schema()
    sim = UberSimAdapter(clock=clock, rng_seed=1)
    booking = await sim.confirm(await _prepare(sim, store, log, clock), idempotency_key="K")
    store.put_booking(booking)

    statuses = [
        (
            await cancel_booking(
                CancelArgs(booking_id=booking_id),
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
        )["status"]
        for booking_id in ("unknown", booking.booking_id, booking.booking_id)
    ]

    assert statuses == ["rejected", "cancelled", "rejected"]  # noqa: S101 pytest assertion
    _assert_every_verified_row_names_the_policy(log, count=3)


class _ManualClock(FrozenClock):
    """Monotonic time moves only when a test says so."""

    def __init__(self) -> None:
        super().__init__(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
        self.elapsed_ms = 0

    def monotonic_ns(self) -> int:
        return self.elapsed_ms * 1_000_000


class _SlowSim(UberSimAdapter):
    """confirm and cancel take 250 ms each."""

    def __init__(self, clock: _ManualClock) -> None:
        super().__init__(clock=clock, rng_seed=1)
        self._manual = clock

    async def confirm(self, draft: Draft, idempotency_key: str) -> Booking:
        self._manual.elapsed_ms += 250
        return await super().confirm(draft, idempotency_key)

    async def cancel(self, booking: Booking, idempotency_key: str) -> Booking:
        self._manual.elapsed_ms += 250
        return await super().cancel(booking, idempotency_key)


class _SlowHuman(CapturingChannel):
    """Takes 10 s to approve, which must not count as latency."""

    def __init__(self, clock: _ManualClock) -> None:
        super().__init__(clock)
        self._manual = clock

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self._manual.elapsed_ms += 10_000
        return await super().request(req)


class _SlowStore(SqliteStateStore):
    """Reading a booking takes 7 ms."""

    def __init__(self, db_path: Path, clock: _ManualClock) -> None:
        super().__init__(db_path=db_path)
        self._manual = clock

    def get_booking(self, booking_id: str) -> Booking | None:
        self._manual.elapsed_ms += 7
        return super().get_booking(booking_id)


@pytest.mark.asyncio
async def test_executed_latency_is_the_measured_provider_or_recall_time(
    tmp_path: Path, log: JSONLActionLog, meter: CostMeter
) -> None:
    clock = _ManualClock()
    store = _SlowStore(tmp_path / "s.db", clock)
    store.apply_schema()
    sim = _SlowSim(clock)
    draft = await _prepare(sim, store, log, clock)

    booked = await confirm_booking(
        ConfirmArgs(draft_id=draft.draft_id),
        provider=sim,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=_SlowHuman(clock),
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )
    for _ in range(2):  # the fixed key makes the second call a replay
        await cancel_booking(
            CancelArgs(booking_id=booked["booking_id"]),
            provider=sim,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=_SlowHuman(clock),
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
            key_factory=lambda *_: "K-CANCEL",
        )

    executed = [r for r in log.read("S") if r["kind"] == "executed"]
    assert [(r["tool"], r["replayed"], r["latency_ms"]) for r in executed] == [  # noqa: S101 pytest assertion
        ("confirm_booking", False, 250),
        ("cancel_booking", False, 250),
        ("cancel_booking", True, 7),
    ]


def test_recorder_does_not_log_a_second_outcome(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter
) -> None:
    def reject_then_raise() -> None:
        with _recorder(log, clock, meter) as recorder:
            recorder.outcome("rejected", {"reason": "user declined"})
            raise RuntimeError("late")

    with pytest.raises(RuntimeError, match="late"):
        reject_then_raise()

    assert [r["kind"] for r in log.read("S")] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert log.read("S")[1]["status"] == "rejected"  # noqa: S101 pytest assertion


def test_recorder_closes_the_action_when_the_block_forgets_its_outcome(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter
) -> None:
    with _recorder(log, clock, meter):
        pass

    assert [r["kind"] for r in log.read("S")] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert log.read("S")[1]["status"] == "error"  # noqa: S101 pytest assertion


def test_failed_error_outcome_does_not_replace_the_original_exception(
    tmp_path: Path, clock: FrozenClock, meter: CostMeter
) -> None:
    class LogFailingOnOutcome(JSONLActionLog):
        def emit(self, row: dict[str, Any]) -> None:
            if row["kind"] == "outcome":
                raise OSError("disk full")
            super().emit(row)

    with (
        capture_logs() as captured,
        pytest.raises(RuntimeError, match="original"),
        _recorder(LogFailingOnOutcome(log_dir=tmp_path), clock, meter),
    ):
        raise RuntimeError("original")

    assert [e["event"] for e in captured] == ["gated.outcome_emit_failed"]  # noqa: S101 pytest assertion


# ---------- approved == executed (the approval check) ----------


class _Harness:
    """A prepared draft and everything run_gated needs to confirm it."""

    def __init__(self, tmp_path: Path, clock: FrozenClock, log: JSONLActionLog) -> None:
        self.clock = clock
        self.log = log
        self.store = SqliteStateStore(db_path=tmp_path / "s.db")
        self.store.apply_schema()
        self.sim = UberSimAdapter(clock=clock, rng_seed=1)
        self.executed: list[str] = []

    async def draft(self) -> Draft:
        return await _prepare(self.sim, self.store, self.log, self.clock)

    def action(
        self,
        draft: Draft,
        *,
        recheck: Callable[[], Awaitable[Draft | Rejection]] | None = None,
    ) -> GatedAction[Draft]:
        async def execute(verified: Draft, key: str) -> Booking:
            self.executed.append(verified.draft_id)
            return await self.sim.confirm(verified, idempotency_key=key)

        return GatedAction(
            scope="confirm",
            key="K-APPROVAL",
            provider_name=self.sim.name,
            checks={"draft_found": True},
            policy_request=lambda: CancelPolicyRequest(booking_id="B"),
            gate=ConfirmationRequest(
                subject_id=draft.draft_id,
                subject_kind="draft",
                summary="Confirm UberX?",
                fingerprint=draft.fingerprint,
                displayed_price=draft.option_snapshot.price,
                expires_at=draft.expires_at,
            ),
            subject=draft,
            execute=execute,
            done_status="confirmed",
            fingerprint_of=lambda d: fingerprint(d.option_snapshot),
            recheck=recheck,
        )

    async def run(
        self,
        action: GatedAction[Draft],
        channel: ConfirmationChannel,
        meter: CostMeter,
        policy: StubPolicy = ALLOW_ALL,
    ) -> dict[str, Any]:
        with _recorder(self.log, self.clock, meter) as recorder:
            return await run_gated(
                action,
                recorder=recorder,
                store=self.store,
                policy=policy,
                channel=channel,
                clock=self.clock,
            )

    def rows(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for r in self.log.read("S") if r["action_id"] == result["action_id"]]


class _ForgingChannel:
    """Approves, but with evidence edited by ``forge``: a channel that lies about what it showed."""

    def __init__(
        self,
        clock: FrozenClock,
        forge: Callable[[ConfirmationDetails], ConfirmationDetails | None],
    ) -> None:
        self._clock = clock
        self._forge = forge
        self.calls = 0

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.calls += 1
        honest = approve(req, self._clock)
        assert honest.evidence is not None  # noqa: S101 pytest assertion
        return honest.model_copy(update={"evidence": self._forge(honest.evidence)})


def _assert_rejected_as_mismatch(
    h: _Harness, result: dict[str, Any], **expected: bool
) -> dict[str, Any]:
    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "approval mismatch"  # noqa: S101 pytest assertion
    rows = h.rows(result)
    assert [r["kind"] for r in rows] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    verified = rows[1]
    assert verified["result"] == "rejected"  # noqa: S101 pytest assertion
    assert verified["reason"] == "approval mismatch"  # noqa: S101 pytest assertion
    assert "approval_fingerprint_match" not in verified["checks"]  # noqa: S101 pytest assertion
    check = verified["checks"]["approval_check"]
    for key, value in expected.items():
        assert check[key] is value, key  # noqa: S101 pytest assertion
    assert rows[2]["status"] == "rejected"  # noqa: S101 pytest assertion
    assert h.executed == []  # noqa: S101 pytest assertion
    return check


@pytest.mark.asyncio
async def test_approved_fingerprint_differing_from_the_executed_one_aborts(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    """The approver saw another fingerprint: logged rejection, no execution, claim released."""
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()
    liar = _ForgingChannel(clock, lambda e: e.model_copy(update={"option_fingerprint": "0" * 64}))

    with capture_logs() as captured:
        result = await h.run(h.action(draft), liar, meter)

    _assert_rejected_as_mismatch(
        h, result, evidence_present=True, payload_hash_match=True, fingerprint_match=False
    )
    mismatch_events = [e for e in captured if e["event"] == "gated.approval_mismatch"]
    assert len(mismatch_events) == 1  # noqa: S101 pytest assertion
    assert mismatch_events[0]["log_level"] == "warning"  # noqa: S101 pytest assertion
    assert mismatch_events[0]["scope"] == "confirm"  # noqa: S101 pytest assertion

    # The claim was released: an honest retry prompts again and confirms.
    honest = CapturingChannel(clock)
    retry = await h.run(h.action(draft), honest, meter)
    assert retry["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert len(honest.captured) == 1  # noqa: S101 pytest assertion
    assert h.executed == [draft.draft_id]  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_recheck_subject_differing_from_what_was_shown_aborts(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()
    swapped = draft.model_copy(
        update={
            "option_snapshot": draft.option_snapshot.model_copy(
                update={"price": Money(amount_cents=1, currency="USD")}
            )
        }
    )

    async def recheck() -> Draft | Rejection:
        return swapped

    result = await h.run(h.action(draft, recheck=recheck), CapturingChannel(clock), meter)

    _assert_rejected_as_mismatch(
        h, result, evidence_present=True, payload_hash_match=True, fingerprint_match=False
    )


@pytest.mark.asyncio
async def test_approval_without_evidence_aborts(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()

    result = await h.run(h.action(draft), _ForgingChannel(clock, lambda _e: None), meter)

    _assert_rejected_as_mismatch(
        h, result, evidence_present=False, payload_hash_match=False, fingerprint_match=False
    )


@pytest.mark.asyncio
async def test_presented_payload_hash_mismatch_aborts(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()
    liar = _ForgingChannel(
        clock, lambda e: e.model_copy(update={"presented_payload_hash": "0" * 64})
    )

    result = await h.run(h.action(draft), liar, meter)

    _assert_rejected_as_mismatch(
        h, result, evidence_present=True, payload_hash_match=False, fingerprint_match=True
    )


@pytest.mark.asyncio
async def test_escalated_prompt_is_hashed_as_shown_with_the_policy_line(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()
    escalate = StubPolicy(
        lambda _r: PolicyDecision(decision="escalate", reasons=(PolicyReason.OVER_RIDE_CAP,))
    )
    channel = CapturingChannel(clock)

    result = await h.run(h.action(draft), channel, meter, policy=escalate)

    assert result["status"] == "confirmed"  # noqa: S101 pytest assertion
    [shown] = channel.captured
    assert "\nPolicy: over the per-ride spend cap" in shown.summary  # noqa: S101 pytest assertion
    verified = h.rows(result)[1]
    evidence = verified["checks"]["confirmation"]["evidence"]
    assert evidence["presented_payload_hash"] == presented_payload_hash(shown)  # noqa: S101 pytest assertion
    assert verified["checks"]["approval_fingerprint_match"] is True  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_replay_does_not_prompt_and_joins_the_original_evidence_by_key(
    tmp_path: Path, clock: FrozenClock, log: JSONLActionLog, meter: CostMeter
) -> None:
    """Invariant 2: the replay never reaches the channel; its evidence is the original's."""
    h = _Harness(tmp_path, clock, log)
    draft = await h.draft()
    channel = CapturingChannel(clock)

    original = await h.run(h.action(draft), channel, meter)
    replay = await h.run(h.action(draft), channel, meter)

    assert original["status"] == replay["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert len(channel.captured) == 1  # noqa: S101 pytest assertion
    assert h.executed == [draft.draft_id]  # noqa: S101 pytest assertion

    first = {r["kind"]: r for r in h.rows(original)}
    again = {r["kind"]: r for r in h.rows(replay)}
    assert again["verified"]["checks"]["idempotency"] == "recalled"  # noqa: S101 pytest assertion
    assert "confirmation" not in again["verified"]["checks"]  # noqa: S101 pytest assertion
    assert again["executed"]["replayed"] is True  # noqa: S101 pytest assertion
    assert first["executed"]["replayed"] is False  # noqa: S101 pytest assertion
    assert first["executed"]["idempotency_key"] == again["executed"]["idempotency_key"]  # noqa: S101 pytest assertion
    assert first["verified"]["checks"]["confirmation"]["evidence"]["approver_id"] == "spy"  # noqa: S101 pytest assertion
