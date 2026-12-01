"""Unit tests for tools/geocode_ledger.py — session-scoped record of geocoder output."""

from __future__ import annotations

from agentic_cab.core.ids import parse_session_id
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.geocode_ledger import GeocodeLedger


def _ref(formatted: str = "1 Ledger Way, Testville") -> AddressRef:
    return AddressRef(
        raw="raw text",
        formatted=formatted,
        lat=12.3456789,
        lng=-98.7654321,
        confidence=0.9,
        provider_metadata={"alternates": []},
    )


def test_record_returns_canonical_ulid() -> None:
    geocode_id = GeocodeLedger().record(_ref())
    # parse_session_id validates the canonical-ULID shape shared by every id kind.
    assert parse_session_id(geocode_id) == geocode_id  # noqa: S101 pytest assertion


def test_get_returns_exact_recorded_ref() -> None:
    ledger = GeocodeLedger()
    ref = _ref()
    geocode_id = ledger.record(ref)
    assert ledger.get(geocode_id) == ref  # noqa: S101 pytest assertion


def test_get_unknown_id_returns_none() -> None:
    assert GeocodeLedger().get("01ARZ3NDEKTSV4RRFFQ69G5FAV") is None  # noqa: S101 pytest assertion


def test_two_records_get_distinct_ids() -> None:
    ledger = GeocodeLedger()
    first = ledger.record(_ref("First"))
    second = ledger.record(_ref("Second"))
    assert first != second  # noqa: S101 pytest assertion
    assert ledger.get(first) == _ref("First")  # noqa: S101 pytest assertion
    assert ledger.get(second) == _ref("Second")  # noqa: S101 pytest assertion
