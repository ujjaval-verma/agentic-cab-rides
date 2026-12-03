"""The single cancel eligibility + fee policy. Pure; imports only core.types.

Every provider and the cancel tool read the rules from here, so they are written once:

    requested | matched  → CancelQuote, $0.00 (free before the driver is on the way)
    driver_arriving      → CancelQuote, $5.00 flat
    in_progress          → NotCancellable("ride_in_progress")
    completed            → NotCancellable("completed")
    cancelled | failed   → NotCancellable("already_terminal")

The ``match`` is exhaustive (``assert_never``), so pyright strict flags a new
``BookingStatus`` member that has no rule.
"""

from __future__ import annotations

from typing import assert_never

from agentic_cab.core.types import BookingStatus, CancelQuote, Money, NotCancellable

_FREE = Money(amount_cents=0, currency="USD")
_DRIVER_ON_THE_WAY_FEE = Money(amount_cents=500, currency="USD")


def quote_for_status(booking_id: str, status: BookingStatus) -> CancelQuote | NotCancellable:
    """Return the cancel quote for a booking in ``status``. Never raises."""
    match status:
        case BookingStatus.REQUESTED | BookingStatus.MATCHED:
            return CancelQuote(booking_id=booking_id, fee=_FREE, status_at_quote=status)
        case BookingStatus.DRIVER_ARRIVING:
            return CancelQuote(
                booking_id=booking_id, fee=_DRIVER_ON_THE_WAY_FEE, status_at_quote=status
            )
        case BookingStatus.IN_PROGRESS:
            return NotCancellable(
                booking_id=booking_id, status_at_quote=status, reason="ride_in_progress"
            )
        case BookingStatus.COMPLETED:
            return NotCancellable(booking_id=booking_id, status_at_quote=status, reason="completed")
        case BookingStatus.CANCELLED | BookingStatus.FAILED:
            return NotCancellable(
                booking_id=booking_id, status_at_quote=status, reason="already_terminal"
            )
        case _:
            assert_never(status)


__all__ = ["quote_for_status"]
