"""confirm_booking — the gated tool. See spec §7 + CLAUDE.md inv. 2, 3, 4, 5, 6.

Algorithm:
  1. Load draft; reject if missing / expired / already consumed.
  2. Fingerprint check — abort on mismatch (invariant 3).
  2a. Intent/route agreement — for ride drafts with a route, intent_snapshot pickup and
      dropoff (formatted, lat, lng), party_size and when must equal the fingerprinted
      route exactly; reject before re-quote, claim and gate on any mismatch.
  3. Re-quote via provider.discover(); on drift above the threshold, prepare and save a
     new draft and return price_changed before the gate (invariant 4).
  3a. Intent guard — must be a RideIntent with RideOptionDetails carrying a route
      (the confirmation summary renders only from that fingerprinted route).
  3b. Compute intent_hash from stable user inputs + chosen vehicle class.
  3c. Look up active prior booking; if found and no nonce → duplicate_intent (invariant 2).
  3d. Compute generation = count of terminal prior bookings for this intent.
  4. Derive intent-bound idempotency key (intent_hash, generation, nonce).
  5. run_gated (tools/gated.py): claim → policy → gate → policy again → provider.confirm()
     on the verified draft → finalize, then consume_draft + set_booking_intent_hash. If the
     key recalls a booking that has since ended, the action runs again under the next
     generation's key.

Four-row log pattern (invariant 6):
  requested → verified → executed → outcome
  verified.result == 'rejected' short-circuits: NO executed row follows.
  duplicate_intent short-circuit fires BEFORE the gate (invariant 2).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import BaseModel

from agentic_cab.core.constants import RE_QUOTE_DRIFT_THRESHOLD_CENTS
from agentic_cab.core.fingerprint import fingerprint
from agentic_cab.core.ids import confirm_idempotency_key, intent_hash
from agentic_cab.core.ports import (
    ActionLog,
    BookingProvider,
    Clock,
    ConfirmationChannel,
    ConfirmationRequest,
    CostMeter,
    GeoPoint,
    PolicyPort,
    RidePolicyRequest,
    StateStore,
)
from agentic_cab.core.types import (
    TERMINAL_STATUSES,
    AddressRef,
    Booking,
    Draft,
    Option,
    RideIntent,
    RideOptionDetails,
    RideRoute,
    RouteStop,
)
from agentic_cab.tools.gated import ActionRecorder, GatedAction, run_gated
from agentic_cab.tools.summary_format import money_text, one_line, stop_line, when_text

DESCRIPTION: Final[str] = "Confirm a draft (gated — user will be asked to approve)."


class ConfirmArgs(BaseModel):
    draft_id: str
    intent_override_nonce: str | None = None


def _ride(option: Option) -> tuple[RideOptionDetails, RideRoute]:
    details = option.details
    if not isinstance(details, RideOptionDetails) or details.route is None:
        raise ValueError("needs a ride option with a route")
    return details, details.route


def confirm_summary(option: Option) -> str:
    """Render the text the human approves on, from the fingerprinted option only.

    Never reads intent_snapshot, tool args or anything model-authored beyond what the
    fingerprint already covers. Raises ValueError for an option without a ride route;
    confirm_booking rejects such drafts before reaching the gate.
    """
    _, route = _ride(option)
    return "\n".join(
        [
            f"Confirm {one_line(option.title)}?",
            stop_line("Pickup", route.pickup),
            stop_line("Dropoff", route.dropoff),
            f"Pickup time: {when_text(route.when)}",
            f"Party size: {route.party_size}",
            f"Price: {money_text(option.price)}",
        ]
    )


def _summary(draft: Draft) -> str:
    return confirm_summary(draft.option_snapshot)


def _policy_request(option: Option, store: StateStore, now: datetime) -> RidePolicyRequest:
    """What the policy decides on: the fingerprinted option and the current UTC day's spend."""
    details, route = _ride(option)
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    when = now if route.when == "now" else route.when
    return RidePolicyRequest(
        price=option.price,
        spent_today_cents=store.booked_cents_since(midnight, option.price.currency),
        # A time without a zone is UTC, as the confirmation summary shows it.
        pickup_at=when if when.tzinfo is not None else when.replace(tzinfo=UTC),
        surge_multiplier=details.surge_multiplier,
        pickup=GeoPoint(lat=route.pickup.lat, lng=route.pickup.lng),
        dropoff=GeoPoint(lat=route.dropoff.lat, lng=route.dropoff.lng),
    )


def _intent_route_mismatches(intent: RideIntent, route: RideRoute) -> list[str]:
    """Names of route fields where the (unfingerprinted) intent disagrees with the route.

    Exact equality on purpose: the provider copies these values straight from the intent,
    so any difference means the stored intent was altered. Only field names are returned,
    never values (invariant 8).
    """
    mismatches: list[str] = []
    stops: tuple[tuple[str, AddressRef, RouteStop], ...] = (
        ("pickup", intent.pickup, route.pickup),
        ("dropoff", intent.dropoff, route.dropoff),
    )
    for name, ref, stop in stops:
        if ref.formatted != stop.formatted:
            mismatches.append(f"{name}.formatted")
        if ref.lat != stop.lat:
            mismatches.append(f"{name}.lat")
        if ref.lng != stop.lng:
            mismatches.append(f"{name}.lng")
    if intent.party_size != route.party_size:
        mismatches.append("party_size")
    if intent.when != route.when:
        mismatches.append("when")
    return mismatches


def _validate_draft(
    draft_id: str,
    store: StateStore,
    now: datetime,
) -> tuple[Draft | None, dict[str, Any], str | None]:
    """Return (draft, checks, rejection_reason) — reason is None when valid."""
    draft = store.get_draft(draft_id)
    if draft is None:
        return None, {"draft_found": False}, "unknown draft"

    if draft.expires_at < now:
        return None, {"draft_found": True, "draft_expired": True}, "draft expired"

    if store.get_draft_consumed_at(draft_id) is not None:
        return (
            None,
            {"draft_found": True, "draft_expired": False, "already_consumed": True},
            "draft already consumed",
        )

    fp_now = fingerprint(draft.option_snapshot)
    if fp_now != draft.fingerprint:
        return (
            None,
            {"draft_found": True, "draft_expired": False, "fingerprint_match": False},
            "fingerprint mismatch",
        )

    # 2a. Intent/route agreement: intent_snapshot is not fingerprinted but feeds the
    # re-quote and intent_hash, so it must equal the fingerprinted route. Rejected before
    # the re-quote, claim and gate, so no release_claim is needed. Other shapes fall
    # through to the 3a guards in confirm_booking.
    details = draft.option_snapshot.details
    if (
        isinstance(draft.intent_snapshot, RideIntent)
        and isinstance(details, RideOptionDetails)
        and details.route is not None
    ):
        mismatches = _intent_route_mismatches(draft.intent_snapshot, details.route)
        if mismatches:
            return (
                None,
                {
                    "draft_found": True,
                    "draft_expired": False,
                    "already_consumed": False,
                    "fingerprint_match": True,
                    "intent_route_match": False,
                    "intent_route_mismatches": mismatches,
                },
                "intent_route_mismatch",
            )

    return (
        draft,
        {
            "draft_found": True,
            "draft_expired": False,
            "already_consumed": False,
            "fingerprint_match": True,
        },
        None,
    )


def _compute_intent_context(
    draft: Draft,
    *,
    store: StateStore,
    nonce: str | None,
    clock: Clock,
    requote_drift_cents: int,
    emit_verified: Callable[..., None],
    base_checks: dict[str, Any],
) -> tuple[str, int, tuple[str, dict[str, Any] | None] | None]:
    """Steps 3a-3d: guard intent type, compute intent_hash, check dedup, derive generation.

    Returns (intent_hash_hex, generation, rejection_info | None).
    rejection_info is a (status, result_dict) tuple for recorder.outcome when not None.
    emit_verified is called with the rejection before returning a non-None rejection.
    """
    # 3a. Intent guard — ride-only for now (appointment hashing tracked in FOLLOWUPS).
    if not isinstance(draft.intent_snapshot, RideIntent):
        emit_verified(
            {**base_checks, "intent_snapshot_missing": True},
            "rejected",
            "intent_snapshot_missing_or_unsupported",
        )
        return "", 0, ("rejected", {"reason": "intent_snapshot_missing_or_unsupported"})

    # 3b. Compute the intent hash from stable user inputs + chosen vehicle class.
    if not isinstance(draft.option_snapshot.details, RideOptionDetails):
        # Shouldn't happen for ride intents, but guard for type narrowing.
        emit_verified(
            {**base_checks, "intent_snapshot_missing": True},
            "rejected",
            "option_details_unsupported",
        )
        return "", 0, ("rejected", {"reason": "option_details_unsupported"})

    # Fail closed: the confirmation summary renders only from the fingerprinted route,
    # so a ride snapshot without one has nothing trustworthy to show the human.
    # Rejected here, before the idempotency claim, so no release_claim is needed.
    if draft.option_snapshot.details.route is None:
        emit_verified(
            {**base_checks, "option_route_missing": True},
            "rejected",
            "option_route_missing",
        )
        return "", 0, ("rejected", {"reason": "option_route_missing"})

    ih = intent_hash(
        draft.intent_snapshot,
        draft.option_snapshot.details.vehicle_class,
        now=clock.now(),
    )

    # 3c. Look up an active prior booking with this intent. If found and the agent
    #     did not supply a nonce, short-circuit with duplicate_intent.
    existing = store.find_active_booking_by_intent_hash(ih)
    if existing is not None and nonce is None:
        emit_verified(
            {
                "draft_found": True,
                "fingerprint_match": True,
                "requote_price_drift_cents": requote_drift_cents,
                "intent_hash": ih,
                "existing_booking_id": existing.booking_id,
            },
            "rejected",
            "duplicate_intent",
        )
        return (
            ih,
            0,
            (
                "duplicate_intent",
                {"existing_booking_id": existing.booking_id, "existing_status": existing.status},
            ),
        )

    # 3d. Compute generation (count of terminal prior bookings with this intent).
    generation = store.count_terminal_bookings_by_intent_hash(ih)
    return ih, generation, None


async def confirm_booking(
    args: ConfirmArgs,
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
) -> dict[str, Any]:
    with ActionRecorder(
        tool="confirm_booking",
        args={"draft_id": args.draft_id},
        policy=policy.ref,
        log=log,
        clock=clock,
        meter=meter,
        session_id=session_id,
        turn_id=turn_id,
    ) as recorder:
        return await _confirm(
            args,
            recorder=recorder,
            provider=provider,
            store=store,
            policy=policy,
            channel=channel,
            clock=clock,
        )


async def _confirm(
    args: ConfirmArgs,
    *,
    recorder: ActionRecorder,
    provider: BookingProvider,
    store: StateStore,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    clock: Clock,
) -> dict[str, Any]:
    # Steps 1, 2 + 2a: validate draft, fingerprint and intent/route agreement
    draft_or_none, checks, rejection = _validate_draft(args.draft_id, store, clock.now())
    if rejection is not None:
        recorder.verified(checks, "rejected", rejection)
        return recorder.outcome("rejected", {"reason": rejection})

    # Narrowing: _validate_draft guarantees draft is not None when rejection is None
    draft: Draft = draft_or_none  # type: ignore[assignment]

    # 3. Re-quote — real provider.discover() call (spec §7 + T28).
    # If draft has no intent_snapshot (legacy P1 drafts), drift = 0 (no re-quote possible).
    requote_drift_cents = 0
    _new_draft_id_for_requote: str | None = None
    if draft.intent_snapshot is not None and isinstance(
        draft.option_snapshot.details, RideOptionDetails
    ):
        fresh_options = await provider.discover(draft.intent_snapshot)
        # Match by vehicle_class (option_id changes each discover call; ride-only path)
        _draft_vc = draft.option_snapshot.details.vehicle_class
        _matched = next(
            (
                o
                for o in fresh_options
                if isinstance(o.details, RideOptionDetails) and o.details.vehicle_class == _draft_vc
            ),
            None,
        )
        if _matched is not None:
            requote_drift_cents = (
                _matched.price.amount_cents - draft.option_snapshot.price.amount_cents
            )
            if abs(requote_drift_cents) > RE_QUOTE_DRIFT_THRESHOLD_CENTS:
                # Mint a new draft for the agent to work with at the new price
                new_draft = await provider.prepare(_matched.option_id)
                store.put_draft(new_draft)
                _new_draft_id_for_requote = new_draft.draft_id
                price_changed_checks: dict[str, Any] = {
                    "draft_found": True,
                    "fingerprint_match": True,
                    "requote_price_drift_cents": requote_drift_cents,
                    "new_draft_id": _new_draft_id_for_requote,
                }
                recorder.verified(price_changed_checks, "rejected", "price_changed")
                return recorder.outcome(
                    "price_changed",
                    {
                        "new_draft_id": _new_draft_id_for_requote,
                        "new_price_cents": _matched.price.amount_cents,
                    },
                )

    # 3a-3d: compute intent hash, check for duplicate, derive generation.
    ih, generation, _dedup_rejection = _compute_intent_context(
        draft,
        store=store,
        nonce=args.intent_override_nonce,
        clock=clock,
        requote_drift_cents=requote_drift_cents,
        emit_verified=recorder.verified,
        base_checks=checks,
    )
    if _dedup_rejection is not None:
        return recorder.outcome(*_dedup_rejection)

    # 4. Key derived from (intent_hash, generation, nonce) so an agent retry — even across
    # process restarts — produces the same key and recalls the booking instead of re-booking.
    key = confirm_idempotency_key(ih, generation, args.intent_override_nonce)

    def close_draft(booking: Booking) -> None:
        store.consume_draft(args.draft_id, at=clock.now())
        store.set_booking_intent_hash(booking.booking_id, ih)

    def repair_recalled(booking: Booking) -> str | None:
        # A confirm that failed after finalizing may have left intent_hash unset, which hides
        # the booking from the duplicate check and the generation count. Rewriting it is harmless.
        store.set_booking_intent_hash(booking.booking_id, ih)
        if booking.status not in TERMINAL_STATUSES:
            return None
        # That ride is over, so it must not be reported as confirmed. Now that it is counted,
        # the generation has advanced and the key is a new one.
        advanced = store.count_terminal_bookings_by_intent_hash(ih)
        return confirm_idempotency_key(ih, advanced, args.intent_override_nonce)

    # 5. Claim, gate, execute, finalize (invariants 2, 5, 6).
    return await run_gated(
        GatedAction(
            scope="confirm",
            key=key,
            provider_name=provider.name,
            checks={
                "draft_found": True,
                "fingerprint_match": True,
                "requote_price_drift_cents": requote_drift_cents,
            },
            policy_request=lambda: _policy_request(draft.option_snapshot, store, clock.now()),
            gate=ConfirmationRequest(
                subject_id=draft.draft_id,
                subject_kind="draft",
                summary=_summary(draft),
                fingerprint=draft.fingerprint,
                displayed_price=draft.option_snapshot.price,
                expires_at=draft.expires_at,
            ),
            subject=draft,
            execute=lambda verified, key: provider.confirm(verified, idempotency_key=key),
            done_status="confirmed",
            # Recomputed on the draft sent to the provider, not read from draft.fingerprint.
            fingerprint_of=lambda verified: fingerprint(verified.option_snapshot),
            on_recalled=repair_recalled,
            on_executed=close_draft,
        ),
        recorder=recorder,
        store=store,
        policy=policy,
        channel=channel,
        clock=clock,
    )


__all__ = ["ConfirmArgs", "confirm_booking", "confirm_summary"]
