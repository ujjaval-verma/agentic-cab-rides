"""cancel_booking — gated, fee-quoted, idempotent. See spec §7 + CLAUDE.md inv. 2, 5, 6, 10, 11.

Algorithm:
  1. Load booking; reject if missing.
  2. quote_cancel_fee → typed CancelQuote | NotCancellable (rules: core/cancel_policy.py).
     fee_cents + status_at_quote come from the quote BEFORE key derivation (key includes
     both); a NotCancellable quote contributes fee_cents=0. The quote never raises for a
     not-cancellable status. Note: this is a read-only provider call; calling it on a
     replay before claim_or_recall is acceptable. The dedup only guards provider.cancel.
  3. Derive intent-bound idempotency key from (booking_id, fee_cents, status_at_quote);
     claim_or_recall BEFORE status guard — a replay on a booking that already transitioned
     to "cancelled" via the first call must short-circuit here, not fall through to the
     "already cancelled" rejection path (spec §10a). Original approval is canonical.
  4. Reject a NotCancellable quote before the gate (after recall check): "already {status}"
     for cancelled/failed, "cannot cancel; ride in status='{status}'" otherwise.
  5. Gate via ConfirmationChannel on the quoted fee; abort on decline (invariant 2).
  5a. Re-read the booking and re-quote after approval; abort ("quote changed") on any fee or
     status change, so provider.cancel never charges a fee the user did not approve.
     Releases the claim.
  6. Emit verified(ok).
  7. Execute provider.cancel() on the re-read booking; put_booking; emit executed row.
  8. finalize_idempotency; emit outcome(cancelled).

Four-row log pattern (invariant 6):
  requested → verified → executed → outcome
  verified.result == 'rejected' short-circuits: NO executed row follows.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Final

from pydantic import BaseModel

from agentic_cab.core.fingerprint import canonical_json
from agentic_cab.core.ids import cancel_idempotency_key, new_action_id
from agentic_cab.core.ports import (
    ActionLog,
    BookingProvider,
    Clock,
    ConfirmationChannel,
    ConfirmationRequest,
    CostMeter,
    StateStore,
)
from agentic_cab.core.pricing import cost_fields
from agentic_cab.core.types import Booking, Money, NotCancellable, Option, RideOptionDetails
from agentic_cab.tools.summary_format import money_text, one_line, stop_line, when_text

DESCRIPTION: Final[str] = (
    "Cancel an existing booking_id. Gated — user will be asked to approve"
    " the cancellation fee. The fee depends on current ride status."
)


class CancelArgs(BaseModel):
    booking_id: str


def cancel_summary(option: Option, fee: Money) -> str:
    """Render the text the human approves a cancel on.

    Built only from the stored booking snapshot (the fingerprinted option copied at
    confirm time) and the quoted fee, in the same labelled-line style as
    :func:`~agentic_cab.tools.confirm.confirm_summary`.

    A snapshot without a ride route (legacy ``route=None`` rows, non-ride details) still
    renders, with a single ``Route: unavailable`` line: cancelling only reduces exposure,
    and rejecting would leave a real booking the user could never cancel.
    """
    details = option.details
    if isinstance(details, RideOptionDetails) and details.route is not None:
        route = details.route
        route_lines = [
            stop_line("Pickup", route.pickup),
            stop_line("Dropoff", route.dropoff),
            f"Pickup time: {when_text(route.when)}",
            f"Party size: {route.party_size}",
        ]
    else:
        route_lines = ["Route: unavailable"]
    return "\n".join([f"Cancel {one_line(option.title)}?", *route_lines, f"Fee: {money_text(fee)}"])


def _cancel_fingerprint(booking_id: str, fee_cents: int, status_at_quote: str) -> str:
    """Compute a gate-consent fingerprint for a cancel action.

    Hashes (booking_id, fee_cents, status_at_quote).  The fee and status are hashed
    directly; the title and route lines the user sees come from the immutable stored
    booking snapshot named by ``booking_id``, which this fingerprint already binds, so
    they need no separate entry in the payload.

    Deliberately does NOT include an ``"op"`` discriminator — the gate is already scoped
    to this specific tool-call, so no cross-scope collision is possible.

    This is the *gate* fingerprint counterpart to
    :func:`~agentic_cab.core.ids.cancel_idempotency_key`, which DOES include
    ``"op": "cancel"`` so that confirm-scope and cancel-scope keys can safely coexist in
    the shared ``idempotency_keys`` table without colliding.  The two functions serve
    different purposes and intentionally hash different payloads.
    """
    payload = {"booking_id": booking_id, "fee_cents": fee_cents, "status_at_quote": status_at_quote}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


async def _reread_and_requote(
    provider: BookingProvider,
    store: StateStore,
    booking_id: str,
    fee_cents: int,
    status_at_quote: str,
) -> tuple[Booking | None, dict[str, Any] | None]:
    """Re-read the booking and re-quote that copy.

    Returns ``(booking, None)`` when the approved quote still holds, else ``(None, change)``
    with the new ``{fee_cents, status}`` (or ``{booking_found: False}``).
    """
    booking = store.get_booking(booking_id)
    if booking is None:
        return None, {"booking_found": False}
    requote = await provider.quote_cancel_fee(booking)
    requote_fee_cents = 0 if isinstance(requote, NotCancellable) else requote.fee.amount_cents
    requote_status = requote.status_at_quote.value
    if requote_fee_cents == fee_cents and requote_status == status_at_quote:
        return booking, None
    return None, {"fee_cents": requote_fee_cents, "status": requote_status}


async def cancel_booking(
    args: CancelArgs,
    *,
    provider: BookingProvider,
    store: StateStore,
    log: ActionLog,
    channel: ConfirmationChannel,
    clock: Clock,
    meter: CostMeter,
    session_id: str,
    turn_id: str,
    key_factory: Callable[[str, int, str], str] = cancel_idempotency_key,
) -> dict[str, Any]:
    action_id = new_action_id()
    log.emit(
        {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "turn_id": turn_id,
            "action_id": action_id,
            "kind": "requested",
            "tool": "cancel_booking",
            "args": {"booking_id": args.booking_id},
            "actor": "agent",
        }
    )

    def _emit_verified(checks: dict[str, Any], result_str: str, reason: str | None = None) -> None:
        row: dict[str, Any] = {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "action_id": action_id,
            "kind": "verified",
            "tool": "cancel_booking",
            "checks": checks,
            "result": result_str,
        }
        if reason is not None:
            row["reason"] = reason
        log.emit(row)

    def _emit_outcome(
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "outcome",
                "tool": "cancel_booking",
                "status": status,
                "result": result,
                "error": error,
                **cost_fields(meter.drain()),
            }
        )
        out: dict[str, Any] = {"status": status, "action_id": action_id}
        if result:
            out.update(result)
        return out

    # Step 1: Load booking; reject if missing.
    booking = store.get_booking(args.booking_id)
    if booking is None:
        _emit_verified({"booking_found": False}, "rejected", "unknown booking")
        return _emit_outcome("rejected", {"reason": "unknown booking"})

    # Step 2: Quote BEFORE deriving the idempotency key. The key is bound to
    # (booking_id, fee_cents, status_at_quote) so the user's fee-consent is captured in the
    # key — two cancels quoted at different fees are different intents. The quote is typed
    # (CancelQuote | NotCancellable) and never raises for a not-cancellable status.
    # quote_cancel_fee is a read-only provider call; calling it on a replay before
    # claim_or_recall is acceptable overhead; the dedup only guards the mutation (provider.cancel).
    quote = await provider.quote_cancel_fee(booking)
    # Plain str (not the StrEnum member) so the key's canonical JSON stays byte-identical.
    status_at_quote = quote.status_at_quote.value
    # A NotCancellable quote has no fee; 0 keeps terminal-status keys byte-identical (inv. 5).
    fee_cents = 0 if isinstance(quote, NotCancellable) else quote.fee.amount_cents

    # Step 3: Derive intent-bound key; claim_or_recall BEFORE the status guard (invariant 5 +
    # spec §10a). A second cancel call on the same intent must short-circuit here even if the
    # booking is now "cancelled" (because the first call put it there). Original approval is
    # canonical.
    key = key_factory(args.booking_id, fee_cents, status_at_quote)
    claim = store.claim_or_recall(key, scope="cancel")
    if claim.status == "recalled" and claim.booking_id is not None:
        # Re-fetch from the store so events and status are current (closes Booking.events
        # round-trip inconsistency: finalize_idempotency snapshot may have stale events).
        recalled_booking = store.get_booking(claim.booking_id)
        _emit_verified(
            {
                "booking_found": True,
                "status": booking.status.value,
                "idempotency": "recalled",
            },
            "ok",
        )
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "executed",
                "tool": "cancel_booking",
                "provider": provider.name,
                "method": "cancel",
                "idempotency_key": key,
                "request": {"booking_id": args.booking_id},
                "latency_ms": 0,
                "replayed": True,
            }
        )
        booking_id_out = recalled_booking.booking_id if recalled_booking else claim.booking_id
        return _emit_outcome("cancelled", {"booking_id": booking_id_out})

    # Step 4: A NotCancellable quote rejects BEFORE the gate (AFTER the recall check).
    if isinstance(quote, NotCancellable):
        reason = (
            f"already {status_at_quote}"
            if quote.reason == "already_terminal"
            else f"cannot cancel; ride in status={status_at_quote!r}"
        )
        _emit_verified({"booking_found": True, "status": status_at_quote}, "rejected", reason)
        return _emit_outcome("rejected", {"reason": reason})

    # Step 5: Gate (invariant 2) — ConfirmationChannel owns the y/n decision.
    fee = quote.fee
    fp = _cancel_fingerprint(args.booking_id, fee_cents, status_at_quote)
    req = ConfirmationRequest(
        subject_id=args.booking_id,
        subject_kind="booking",
        summary=cancel_summary(booking.summary, fee),
        fingerprint=fp,
        details={
            "booking_id": args.booking_id,
            "fee_cents": fee_cents,
            "status_at_quote": status_at_quote,
        },
        expires_at=clock.now() + timedelta(seconds=60),
    )
    confirmation = await channel.request(req)
    base_checks: dict[str, Any] = {
        "booking_found": True,
        "status": status_at_quote,
        "fee_cents": fee_cents,
        "confirmation": confirmation.model_dump(mode="json"),
    }
    if not confirmation.approved:
        # Release the in_progress claim so a subsequent retry with the same
        # (booking_id, fee_cents, status_at_quote) is not permanently blocked.
        # Symmetric to confirm_booking's release on decline (invariant 5).
        store.release_claim(key, scope="cancel")
        _emit_verified(base_checks, "rejected", "user declined")
        return _emit_outcome("rejected", {"reason": "user declined"})

    # Step 5a: Re-read the booking and re-quote after approval. `booking` predates the gate;
    # a status move while the gate was open (e.g. a track from another session) would charge
    # a fee the user never approved. Abort on any fee or status change.
    current, requote_change = await _reread_and_requote(
        provider, store, args.booking_id, fee_cents, status_at_quote
    )
    if current is None:
        # Release the claim as on a decline: the approved intent was never executed.
        store.release_claim(key, scope="cancel")
        _emit_verified({**base_checks, "requote": requote_change}, "rejected", "quote changed")
        return _emit_outcome("rejected", {"reason": "quote changed"})

    # Step 6: Emit verified(ok) — after gate passes.
    _emit_verified(base_checks, "ok")

    # Steps 7 + 8: Execute + persist (try/except so the action_id always closes).
    try:
        updated_booking = await provider.cancel(current, idempotency_key=key)
        # Saved first, so a failure below never leaves a cancelled ride stored as active.
        store.put_booking(updated_booking)
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "executed",
                "tool": "cancel_booking",
                "provider": provider.name,
                "method": "cancel",
                "idempotency_key": key,
                "request": {"booking_id": args.booking_id},
                "latency_ms": 0,
                "replayed": False,
            }
        )
        store.finalize_idempotency(key, booking=updated_booking)
    except Exception as e:  # re-raise after closing the action_id in the log
        _emit_outcome("error", error=str(e))
        raise

    return _emit_outcome("cancelled", {"booking_id": updated_booking.booking_id})


__all__ = ["CancelArgs", "cancel_booking", "cancel_summary"]
