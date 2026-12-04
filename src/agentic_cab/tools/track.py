"""track_booking tool — non-gated. Emits requested + outcome rows. Spec §10.

Loads the booking (an unknown id is an error; the provider is not called), returns the
provider's current status for it and records a status change:
when the provider reports a status later in the ride lifecycle than the stored one
(``is_forward_transition``; backward or terminal-to-terminal moves are logged and
skipped), the tool writes it
through ``StateStore.update_booking_status`` as a compare-and-set on the status it read,
plus one ``booking_events`` row ``{"from": <status>, "to": <status>}``. This records what
the provider reported; it is not a user-intent mutation, so it is not gated (invariant 2).
A lost compare-and-set (e.g. a concurrent cancel) is logged and leaves the result as is.
"""

from __future__ import annotations

from typing import Any, Final

import structlog
from pydantic import BaseModel

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, BookingProvider, Clock, StateStore
from agentic_cab.core.types import Booking, BookingEvent, is_forward_transition

DESCRIPTION: Final[str] = (
    "Returns current status of an existing booking_id. Not gated; records any status"
    " change the provider reports."
)

_log = structlog.get_logger(__name__)


class TrackArgs(BaseModel):
    booking_id: str


def _record_status_change(
    store: StateStore, prior: Booking, current: Booking, clock: Clock
) -> None:
    """Persist a provider-reported forward status change; no-op when unchanged.

    A status that does not advance the lifecycle (e.g. a sim rebuilt after a restart
    reporting ``requested`` for an ``in_progress`` ride) is logged and skipped.
    """
    if current.status == prior.status:
        return
    if not is_forward_transition(prior.status, current.status):
        _log.info(
            "track_status_write_skipped_not_forward",
            booking_id=current.booking_id,
            stored_status=prior.status.value,
            reported_status=current.status.value,
        )
        return
    event = BookingEvent(
        ts=clock.now(),
        kind="status_changed",
        payload={"from": prior.status.value, "to": current.status.value},
    )
    applied = store.update_booking_status(
        current.booking_id, current.status, event, expected_status=prior.status
    )
    if not applied:
        _log.info(
            "track_status_write_lost_race",
            booking_id=current.booking_id,
            expected_status=prior.status.value,
            reported_status=current.status.value,
        )


async def track_booking(
    args: TrackArgs,
    *,
    provider: BookingProvider,
    store: StateStore,
    log: ActionLog,
    clock: Clock,
    session_id: str,
    turn_id: str,
) -> dict[str, Any]:
    action_id = new_action_id()

    log.emit(
        {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "turn_id": turn_id,
            "action_id": action_id,
            "kind": "requested",
            "tool": "track_booking",
            "args": args.model_dump(),
            "actor": "agent",
        }
    )

    def _emit_error(error: str) -> dict[str, Any]:
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "outcome",
                "tool": "track_booking",
                "status": "error",
                "result": None,
                "error": error,
            }
        )
        return {"status": "error", "error": error}

    prior = store.get_booking(args.booking_id)
    if prior is None:
        return _emit_error(f"unknown booking: {args.booking_id}")
    try:
        booking = await provider.track(prior)
    except ValueError as exc:
        # Type name only: provider exception text may carry raw addresses (invariant 8).
        return _emit_error(type(exc).__name__)

    _record_status_change(store, prior, booking, clock)

    result: dict[str, Any] = {
        "booking_id": booking.booking_id,
        "status": booking.status.value,
        "summary_title": booking.summary.title,
        "price_cents": booking.summary.price.amount_cents,
    }
    log.emit(
        {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "action_id": action_id,
            "kind": "outcome",
            "tool": "track_booking",
            "status": "ok",
            "result": result,
            "error": None,
        }
    )
    return result
