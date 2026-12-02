"""Shared text helpers for the confirmation-gate summaries (confirm and cancel).

Every interpolated string goes through :func:`one_line`, so provider-, geocoder- or
model-reachable text cannot forge an extra labelled line in the prompt. Money is rendered
with integer arithmetic only (CLAUDE.md invariant 10). Only ``RouteStop`` fields
``{formatted, lat, lng}`` are read, never raw address text (invariant 8).
"""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime
from typing import Literal

from agentic_cab.core.types import Money, RouteStop


def one_line(text: str) -> str:
    """Collapse control and line/paragraph-separator characters to spaces.

    Titles and addresses are provider/geocoder/model-reachable text; without this an
    embedded newline could forge a second labelled line in the confirmation prompt.
    """
    return "".join(" " if _breaks_line(ch) else ch for ch in text)


def _breaks_line(ch: str) -> bool:
    category = unicodedata.category(ch)
    return category.startswith("C") or category in ("Zl", "Zp")


def stop_line(label: str, stop: RouteStop) -> str:
    return f"{label}: {one_line(stop.formatted)} ({stop.lat:.5f}, {stop.lng:.5f})"


def when_text(when: Literal["now"] | datetime) -> str:
    if when == "now":
        return "now"
    aware = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def money_text(price: Money) -> str:
    # Integer arithmetic only (invariant 10).
    cents = price.amount_cents
    return f"${cents // 100}.{cents % 100:02d} {one_line(price.currency)}"


__all__ = ["money_text", "one_line", "stop_line", "when_text"]
