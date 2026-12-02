"""Unit tests for the shared confirmation-summary helpers (CLAUDE.md inv. 10)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from agentic_cab.core.types import Money, RouteStop
from agentic_cab.tools.summary_format import money_text, one_line, stop_line, when_text


@pytest.mark.parametrize(
    ("cents", "expected"),
    [(5, "$0.05 USD"), (1505, "$15.05 USD"), (100000, "$1000.00 USD"), (0, "$0.00 USD")],
)
def test_money_text_uses_integer_cents(cents: int, expected: str) -> None:
    assert money_text(Money(amount_cents=cents, currency="USD")) == expected  # noqa: S101 pytest assertion


def test_money_text_currency_goes_through_one_line() -> None:
    assert money_text(Money(amount_cents=1, currency="US\nD")) == "$0.01 US D"  # noqa: S101 pytest assertion


def test_one_line_collapses_line_breaks() -> None:
    assert one_line("a\nb c") == "a b c"  # noqa: S101 pytest assertion
    assert one_line(f"a{chr(0x2028)}b\x85c") == "a b c"  # noqa: S101 pytest assertion


def test_when_text_now_and_datetime() -> None:
    assert when_text("now") == "now"  # noqa: S101 pytest assertion
    assert when_text(datetime(2026, 5, 19, 12, 30, tzinfo=UTC)) == "2026-05-19 12:30 UTC"  # noqa: S101 pytest assertion
    plus_two = timezone(timedelta(hours=2))
    assert when_text(datetime(2026, 5, 19, 14, 30, tzinfo=plus_two)) == "2026-05-19 12:30 UTC"  # noqa: S101 pytest assertion


def test_stop_line_labels_and_sanitises() -> None:
    stop = RouteStop(formatted="1 Market\nSt", lat=37.79, lng=-122.39)
    assert stop_line("Pickup", stop) == "Pickup: 1 Market St (37.79000, -122.39000)"  # noqa: S101 pytest assertion
