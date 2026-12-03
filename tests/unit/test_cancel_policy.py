"""The single cancel eligibility + fee policy (core/cancel_policy.py).

Parametrised over every BookingStatus member, so adding a member without a rule
fails here (and pyright strict catches the missing match arm).
"""

from __future__ import annotations

import pytest

from agentic_cab.core.cancel_policy import quote_for_status
from agentic_cab.core.types import BookingStatus, CancelQuote, Money, NotCancellable

_FREE = Money(amount_cents=0, currency="USD")
_DRIVER_ON_THE_WAY_FEE = Money(amount_cents=500, currency="USD")

_EXPECTED: dict[BookingStatus, CancelQuote | NotCancellable] = {
    BookingStatus.REQUESTED: CancelQuote(
        booking_id="bk-1", fee=_FREE, status_at_quote=BookingStatus.REQUESTED
    ),
    BookingStatus.MATCHED: CancelQuote(
        booking_id="bk-1", fee=_FREE, status_at_quote=BookingStatus.MATCHED
    ),
    BookingStatus.DRIVER_ARRIVING: CancelQuote(
        booking_id="bk-1", fee=_DRIVER_ON_THE_WAY_FEE, status_at_quote=BookingStatus.DRIVER_ARRIVING
    ),
    BookingStatus.IN_PROGRESS: NotCancellable(
        booking_id="bk-1", status_at_quote=BookingStatus.IN_PROGRESS, reason="ride_in_progress"
    ),
    BookingStatus.COMPLETED: NotCancellable(
        booking_id="bk-1", status_at_quote=BookingStatus.COMPLETED, reason="completed"
    ),
    BookingStatus.CANCELLED: NotCancellable(
        booking_id="bk-1", status_at_quote=BookingStatus.CANCELLED, reason="already_terminal"
    ),
    BookingStatus.FAILED: NotCancellable(
        booking_id="bk-1", status_at_quote=BookingStatus.FAILED, reason="already_terminal"
    ),
}


@pytest.mark.parametrize("status", list(BookingStatus))
def test_every_status_has_a_rule_and_never_raises(status: BookingStatus) -> None:
    assert status in _EXPECTED, f"no expected rule for {status.value!r}"  # noqa: S101 pytest assertion
    assert quote_for_status("bk-1", status) == _EXPECTED[status]  # noqa: S101 pytest assertion


def test_quote_types_are_frozen() -> None:
    quote = quote_for_status("bk-1", BookingStatus.REQUESTED)
    assert isinstance(quote, CancelQuote)  # noqa: S101 pytest assertion
    with pytest.raises(ValueError, match="frozen"):
        quote.booking_id = "bk-2"  # type: ignore[misc]
