"""cancel_booking — gated, fee-quoted, idempotent. See spec §7 + CLAUDE.md inv. 2, 5, 6, 10, 11.

Algorithm:
  1. Load booking; reject if missing.
  2. quote_cancel_fee → typed CancelQuote | NotCancellable (rules: core/cancel_policy.py).
     fee_cents + status_at_quote come from the quote BEFORE key derivation (key includes
     both); a NotCancellable quote contributes fee_cents=0. The quote never raises for a
     not-cancellable status. Note: this is a read-only provider call; calling it on a
     replay before claim_or_recall is acceptable. The dedup only guards provider.cancel.
  3. Derive intent-bound idempotency key from (booking_id, fee_cents, status_at_quote).
     Turn a NotCancellable quote into a rejection: "already {status}" for cancelled/failed,
     "cannot cancel; ride in status='{status}'" otherwise.
  4. run_gated (tools/gated.py): claim → reject or gate on the quoted fee → re-read the
     booking and re-quote → provider.cancel() on the re-read booking → finalize. Any fee or
     status change since the quote aborts ("quote changed"), so provider.cancel never
     charges a fee the user did not approve. The executed-side fingerprint is rebuilt from
     the re-read booking and its re-quote, so the approval check backs this up. The
     policy is evaluated too, but the YAML policy allows every cancel.

Four-row log pattern (invariant 6):
  requested → verified → executed → outcome
  verified.result == 'rejected' short-circuits: NO executed row follows.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

from pydantic import BaseModel

from agentic_cab.core.fingerprint import canonical_json
from agentic_cab.core.ids import cancel_idempotency_key
from agentic_cab.core.ports import (
    ActionLog,
    BookingProvider,
    CancelPolicyRequest,
    Clock,
    ConfirmationChannel,
    ConfirmationRequest,
    CostMeter,
    PolicyPort,
    StateStore,
)
from agentic_cab.core.types import Booking, Money, NotCancellable, Option, RideOptionDetails
from agentic_cab.tools.gated import ActionRecorder, GatedAction, Rejection, run_gated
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


@dataclass(frozen=True)
class _CancelSubject:
    """A booking to cancel, with the fee and status its latest quote gave.

    The executed-side fingerprint is computed from these, so it reflects the state the
    provider will act on rather than what the approver was shown.
    """

    booking: Booking
    fee_cents: int
    status: str


def _subject_fingerprint(subject: _CancelSubject) -> str:
    return _cancel_fingerprint(subject.booking.booking_id, subject.fee_cents, subject.status)


async def _reread_and_requote(
    provider: BookingProvider,
    store: StateStore,
    booking_id: str,
    fee_cents: int,
    status_at_quote: str,
) -> _CancelSubject | Rejection:
    """Re-read the booking and re-quote that copy.

    Returns the re-read booking with its re-quoted fee and status when the approved quote
    still holds, else a rejection whose ``requote`` check is the new ``{fee_cents, status}``
    (or ``{booking_found: False}``).
    """
    booking = store.get_booking(booking_id)
    if booking is None:
        return Rejection("quote changed", {"requote": {"booking_found": False}})
    requote = await provider.quote_cancel_fee(booking)
    requote_fee_cents = 0 if isinstance(requote, NotCancellable) else requote.fee.amount_cents
    requote_status = requote.status_at_quote.value
    if requote_fee_cents == fee_cents and requote_status == status_at_quote:
        return _CancelSubject(booking, requote_fee_cents, requote_status)
    return Rejection(
        "quote changed", {"requote": {"fee_cents": requote_fee_cents, "status": requote_status}}
    )


async def cancel_booking(
    args: CancelArgs,
    *,
    provider: BookingProvider,
    store: StateStore,
    log: ActionLog,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    clock: Clock,
    meter: CostMeter,
    session_id: str,
    turn_id: str,
    key_factory: Callable[[str, int, str], str] = cancel_idempotency_key,
) -> dict[str, Any]:
    with ActionRecorder(
        tool="cancel_booking",
        args={"booking_id": args.booking_id},
        policy=policy.ref,
        log=log,
        clock=clock,
        meter=meter,
        session_id=session_id,
        turn_id=turn_id,
    ) as recorder:
        return await _cancel(
            args,
            recorder=recorder,
            provider=provider,
            store=store,
            policy=policy,
            channel=channel,
            clock=clock,
            key_factory=key_factory,
        )


async def _cancel(
    args: CancelArgs,
    *,
    recorder: ActionRecorder,
    provider: BookingProvider,
    store: StateStore,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    clock: Clock,
    key_factory: Callable[[str, int, str], str],
) -> dict[str, Any]:
    # Step 1: Load booking; reject if missing.
    booking = store.get_booking(args.booking_id)
    if booking is None:
        recorder.verified({"booking_found": False}, "rejected", "unknown booking")
        return recorder.outcome("rejected", {"reason": "unknown booking"})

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

    key = key_factory(args.booking_id, fee_cents, status_at_quote)

    # Step 3: What to put to the user. A NotCancellable quote is rejected inside run_gated,
    # after the recall check: a replay of the cancel that made the booking "cancelled" must
    # return that cancel, not "already cancelled" (invariant 5 + spec §10a).
    checks: dict[str, Any] = {"booking_found": True, "status": status_at_quote}
    gate: ConfirmationRequest | Rejection
    if isinstance(quote, NotCancellable):
        gate = Rejection(
            f"already {status_at_quote}"
            if quote.reason == "already_terminal"
            else f"cannot cancel; ride in status={status_at_quote!r}"
        )
    else:
        checks["fee_cents"] = fee_cents
        gate = ConfirmationRequest(
            subject_id=args.booking_id,
            subject_kind="booking",
            summary=cancel_summary(booking.summary, quote.fee),
            fingerprint=_cancel_fingerprint(args.booking_id, fee_cents, status_at_quote),
            displayed_price=quote.fee,
            expires_at=clock.now() + timedelta(seconds=60),
        )

    # Step 4: Claim, gate, re-quote, execute, finalize (invariants 2, 5, 6).
    return await run_gated(
        GatedAction(
            scope="cancel",
            key=key,
            provider_name=provider.name,
            checks=checks,
            policy_request=lambda: CancelPolicyRequest(booking_id=args.booking_id),
            gate=gate,
            subject=_CancelSubject(booking, fee_cents, status_at_quote),
            execute=lambda current, key: provider.cancel(current.booking, idempotency_key=key),
            done_status="cancelled",
            # From the re-read booking and its re-quote, so a fee or status move fails the
            # approval check even if the re-quote comparison were to let it through.
            fingerprint_of=_subject_fingerprint,
            # `booking` predates the gate; a status move while it was open (e.g. a track from
            # another session) would charge a fee the user never approved.
            recheck=lambda: _reread_and_requote(
                provider, store, args.booking_id, fee_cents, status_at_quote
            ),
        ),
        recorder=recorder,
        store=store,
        policy=policy,
        channel=channel,
        clock=clock,
    )


__all__ = ["CancelArgs", "cancel_booking", "cancel_summary"]
