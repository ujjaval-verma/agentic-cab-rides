"""Shared machinery for the gated tools (confirm_booking, cancel_booking).

The policy decides whether the human is asked; only the human can approve.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from types import TracebackType
from typing import Any, Literal, Self

import structlog

from agentic_cab.core.fingerprint import presented_payload_hash
from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import (
    ActionLog,
    Clock,
    ConfirmationChannel,
    ConfirmationRequest,
    CostMeter,
    PolicyPort,
    PolicyReason,
    PolicyRef,
    PolicyRequest,
    StateStore,
)
from agentic_cab.core.pricing import cost_fields
from agentic_cab.core.types import Booking, ConfirmationDetails

_log = structlog.get_logger(__name__)

# What the human reads on an escalated action. Fixed text, so nothing can be injected into it.
_REASON_TEXT: dict[PolicyReason, str] = {
    PolicyReason.OVER_RIDE_CAP: "over the per-ride spend cap",
    PolicyReason.OVER_DAILY_CAP: "over the daily spend cap",
    PolicyReason.OVER_SURGE_CAP: "surge is above the cap",
    PolicyReason.OUTSIDE_TIME_WINDOW: "outside the allowed hours",
    PolicyReason.OUTSIDE_GEOFENCE: "outside the service area",
    PolicyReason.CURRENCY_MISMATCH: "not in the policy's currency",
}


class ActionRecorder:
    """Writes one gated action's log rows, all under one ``action_id`` (invariant 6).

    Entering the ``with`` block logs ``requested``. Leaving it without an ``outcome``
    logs an error one, so a requested action is always closed, also on an exception or a
    task cancellation. That row names the exception type only, never its text (invariant 8).
    """

    def __init__(
        self: Self,
        *,
        tool: str,
        args: dict[str, Any],
        policy: PolicyRef,
        log: ActionLog,
        clock: Clock,
        meter: CostMeter,
        session_id: str,
        turn_id: str,
    ) -> None:
        self._action_id = new_action_id()
        self._tool = tool
        self._args = args
        self._policy = policy
        self._log = log
        self._clock = clock
        self._meter = meter
        self._session_id = session_id
        self._turn_id = turn_id
        self._outcome_attempted = False

    def __enter__(self: Self) -> Self:
        self._emit("requested", {"turn_id": self._turn_id, "args": self._args, "actor": "agent"})
        return self

    def __exit__(
        self: Self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._outcome_attempted:
            self.fail(exc_type.__name__ if exc_type is not None else "missing outcome")

    def verified(
        self: Self, checks: dict[str, Any], result: str, reason: str | None = None
    ) -> None:
        row: dict[str, Any] = {
            "policy_id": self._policy.policy_id,
            "policy_version": self._policy.version,
            "policy_hash": self._policy.content_hash,
            "checks": checks,
            "result": result,
        }
        if reason is not None:
            row["reason"] = reason
        self._emit("verified", row)

    def executed(
        self: Self,
        *,
        provider: str,
        method: str,
        idempotency_key: str,
        latency_ms: int,
        replayed: bool,
    ) -> None:
        self._emit(
            "executed",
            {
                "provider": provider,
                "method": method,
                "idempotency_key": idempotency_key,
                "request": self._args,
                "latency_ms": latency_ms,
                "replayed": replayed,
            },
        )

    def outcome(
        self: Self,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Close the action, draining the cost meter. Returns the tool's result."""
        self._outcome_attempted = True
        self._emit(
            "outcome",
            {
                "status": status,
                "result": result,
                "error": error,
                **cost_fields(self._meter.drain()),
            },
        )
        return {"status": status, "action_id": self._action_id, **(result or {})}

    def fail(self: Self, error: str) -> None:
        """Close the action as failed. Never raises, so the caller's exception survives."""
        try:
            self.outcome("error", error=error)
        except Exception:
            _log.exception("gated.outcome_emit_failed", action_id=self._action_id)

    def _emit(self: Self, kind: str, fields: dict[str, Any]) -> None:
        self._log.emit(
            {
                "ts": self._clock.now().isoformat(),
                "session_id": self._session_id,
                "action_id": self._action_id,
                "kind": kind,
                "tool": self._tool,
                **fields,
            }
        )


@dataclass(frozen=True)
class Rejection:
    """A refusal to execute. ``checks`` is added to the action's own on the verified row."""

    reason: str
    checks: dict[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class GatedAction[T]:
    """What :func:`run_gated` needs to know about one confirm or cancel.

    ``policy_request`` builds what the policy decides on, afresh for each evaluation.
    ``execute`` hands ``subject`` and the claimed key to the provider. ``fingerprint_of``
    recomputes the fingerprint of the subject about to be executed, which must equal the
    one the approver saw. ``recheck``, when set, runs after approval and returns the subject
    to use instead, or a rejection.
    ``on_recalled``, when set, sees the booking a key already produced. It returns None to
    let that booking stand, or a new key to run the action under instead.
    """

    scope: Literal["confirm", "cancel"]
    key: str
    provider_name: str
    checks: dict[str, Any]
    policy_request: Callable[[], PolicyRequest]
    gate: ConfirmationRequest | Rejection
    subject: T
    execute: Callable[[T, str], Awaitable[Booking]]
    done_status: str
    fingerprint_of: Callable[[T], str]
    recheck: Callable[[], Awaitable[T | Rejection]] | None = None
    on_recalled: Callable[[Booking], str | None] | None = None
    on_executed: Callable[[Booking], None] | None = None


async def run_gated[T](
    action: GatedAction[T],
    *,
    recorder: ActionRecorder,
    store: StateStore,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    clock: Clock,
) -> dict[str, Any]:
    """Claim, apply policy, gate, execute and finalize one action. Returns the tool's result.

    Only the call that created the claim releases it, and only if the provider has not
    returned: after that a retry must recall the booking or stay blocked, never execute again.
    """
    claimed_ns = clock.monotonic_ns()
    claim = store.claim_or_recall(action.key, scope=action.scope)
    if claim.status == "recalled" and claim.booking_id is not None:
        return await _recall(
            action,
            claim.booking_id,
            recorder=recorder,
            store=store,
            policy=policy,
            channel=channel,
            clock=clock,
            claimed_ns=claimed_ns,
        )

    release_on_exit = claim.status == "new"
    try:
        # Before the in_progress check: a rejected action never executes, so another
        # call's unfinished claim must not hide the reason.
        if isinstance(action.gate, Rejection):
            return _reject(recorder, action.checks, action.gate)

        if claim.status != "new":
            recorder.verified(
                {**action.checks, "idempotency": "in_progress"},
                "rejected",
                "concurrent claim in progress",
            )
            return recorder.outcome("in_progress", {"reason": "concurrent claim"})

        checks, subject = await _authorize(action, action.gate, policy=policy, channel=channel)
        if isinstance(subject, Rejection):
            return _reject(recorder, checks, subject)

        recorder.verified(checks, "ok")
        try:
            started_ns = clock.monotonic_ns()
            booking = await action.execute(subject, action.key)
            release_on_exit = False
            latency_ms = _ms_since(started_ns, clock)
            # Saved and finalized first, so a failure below leaves a booking a retry recalls.
            store.put_booking(booking)
            store.finalize_idempotency(action.key, booking=booking)
            recorder.executed(
                provider=action.provider_name,
                method=action.scope,
                idempotency_key=action.key,
                latency_ms=latency_ms,
                replayed=False,
            )
            if action.on_executed is not None:
                action.on_executed(booking)
        except Exception as e:
            recorder.fail(type(e).__name__)  # type only, never the text (invariant 8)
            raise
        return recorder.outcome(action.done_status, {"booking_id": booking.booking_id})
    finally:
        if release_on_exit:
            _release(action, store)


async def _authorize[T](
    action: GatedAction[T],
    gate: ConfirmationRequest,
    *,
    policy: PolicyPort,
    channel: ConfirmationChannel,
) -> tuple[dict[str, Any], T | Rejection]:
    """Put the action to the policy, then the human, then the policy again, then prove that
    what the human approved is what will be executed.

    The second evaluation sees what changed while the prompt was open, such as another ride
    booked under the same daily cap. The approval check can only reject (invariants 2, 3).
    Returns the checks made, and what to execute on or why not.
    """
    decision = policy.evaluate(action.policy_request())
    checks = {**action.checks, "policy": decision.model_dump(mode="json")}
    if decision.decision == "deny":
        return checks, Rejection(f"policy denied: {', '.join(decision.reasons)}")
    if decision.decision == "escalate":
        reasons = "; ".join(_REASON_TEXT[reason] for reason in decision.reasons)
        gate = gate.model_copy(update={"summary": f"{gate.summary}\nPolicy: {reasons}"})

    confirmation = await channel.request(gate)
    checks["confirmation"] = confirmation.model_dump(mode="json")
    if not confirmation.approved:
        return checks, Rejection("user declined")
    subject = action.subject if action.recheck is None else await action.recheck()
    if isinstance(subject, Rejection):
        return checks, subject

    latest = policy.evaluate(action.policy_request())
    if latest.decision != "allow" and latest != decision:  # not what the human approved
        return checks, Rejection(
            f"policy changed: {', '.join(latest.reasons)}",
            {"policy_recheck": latest.model_dump(mode="json")},
        )

    # Last step before execution: `gate` is what was sent to the channel, `subject` what the
    # provider will get. The warning names the scope only; the detail is on the verified row.
    mismatch = _approval_mismatch(confirmation.evidence, gate, action.fingerprint_of(subject))
    if mismatch is not None:
        _log.warning("gated.approval_mismatch", scope=action.scope)
        return checks, Rejection("approval mismatch", {"approval_check": mismatch})
    checks["approval_fingerprint_match"] = True
    return checks, subject


def _approval_mismatch(
    evidence: ConfirmationDetails | None, gate: ConfirmationRequest, executed_fingerprint: str
) -> dict[str, bool] | None:
    """Which parts of the approval fail to match what is about to run, or None if all do.

    The evidence must exist, must hash to the request the channel was handed, and must name
    the fingerprint of that request, which must also be the subject's own.
    """
    present = evidence is not None
    payload_hash_match = (
        evidence is not None and evidence.presented_payload_hash == presented_payload_hash(gate)
    )
    fingerprint_match = (
        evidence is not None
        and evidence.option_fingerprint == gate.fingerprint == executed_fingerprint
    )
    if present and payload_hash_match and fingerprint_match:
        return None
    return {
        "evidence_present": present,
        "payload_hash_match": payload_hash_match,
        "fingerprint_match": fingerprint_match,
    }


async def _recall[T](
    action: GatedAction[T],
    booking_id: str,
    *,
    recorder: ActionRecorder,
    store: StateStore,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    clock: Clock,
    claimed_ns: int,
) -> dict[str, Any]:
    """Return the booking this key already produced. The original approval stands (inv. 2).

    If the tool supplies a new key, run the action under that one instead, gate included.
    """
    booking = store.get_booking(booking_id)
    latency_ms = _ms_since(claimed_ns, clock)
    if action.on_recalled is not None and booking is not None:
        new_key = action.on_recalled(booking)
        if new_key is not None:
            return await run_gated(
                replace(action, key=new_key),
                recorder=recorder,
                store=store,
                policy=policy,
                channel=channel,
                clock=clock,
            )
    recorder.verified({**action.checks, "idempotency": "recalled"}, "ok")
    recorder.executed(
        provider=action.provider_name,
        method=action.scope,
        idempotency_key=action.key,
        latency_ms=latency_ms,
        replayed=True,
    )
    return recorder.outcome(
        action.done_status, {"booking_id": booking.booking_id if booking else booking_id}
    )


def _reject(
    recorder: ActionRecorder, checks: dict[str, Any], rejection: Rejection
) -> dict[str, Any]:
    recorder.verified({**checks, **rejection.checks}, "rejected", rejection.reason)
    return recorder.outcome("rejected", {"reason": rejection.reason})


def _ms_since(start_ns: int, clock: Clock) -> int:
    return (clock.monotonic_ns() - start_ns) // 1_000_000


def _release[T](action: GatedAction[T], store: StateStore) -> None:
    """Free the key for a retry. Never raises, so the caller's result or exception survives."""
    try:
        store.release_claim(action.key, scope=action.scope)
    except Exception:
        _log.exception("gated.release_claim_failed", scope=action.scope, key=action.key)


__all__ = ["ActionRecorder", "GatedAction", "Rejection", "run_gated"]
