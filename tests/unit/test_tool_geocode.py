"""Unit tests for tools/geocode.py — read-only tool, emits requested + outcome only."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_plus

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.geocode import GeocodeArgs, geocode_address
from agentic_cab.tools.geocode_ledger import GeocodeLedger

_FROZEN_CLOCK = FrozenClock(start=datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC))

# ---------------------------------------------------------------------------
# Stub GeocoderPort — DI only, no Nominatim in unit tests
# ---------------------------------------------------------------------------


class _StubGeocoder:
    def __init__(self, ref: AddressRef | Exception) -> None:
        self._ref = ref

    async def geocode(self, query: str) -> AddressRef:
        if isinstance(self._ref, Exception):
            raise self._ref
        return self._ref


def _make_ref(
    *,
    alternates: list[object] | None = None,
    confidence: float = 0.9,
) -> AddressRef:
    return AddressRef(
        raw="123 Main St",
        formatted="123 Main St, Springfield, IL 62701, USA",
        lat=39.7817,
        lng=-89.6501,
        confidence=confidence,
        provider_metadata={"alternates": alternates or []},
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_emits_requested_then_outcome(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    geocoder = _StubGeocoder(_make_ref())
    args = GeocodeArgs(query="123 Main St")

    result = await geocode_address(
        args,
        geocoder=geocoder,
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S1",
        turn_id="T1",
    )

    rows = log.read("S1")
    assert len(rows) == 2, f"Expected 2 rows, got {len(rows)}: {rows}"  # noqa: S101 pytest assertion

    requested, outcome = rows
    assert requested["kind"] == "requested"  # noqa: S101 pytest assertion
    assert outcome["kind"] == "outcome"  # noqa: S101 pytest assertion
    # Both share same action_id
    assert requested["action_id"] == outcome["action_id"]  # noqa: S101 pytest assertion
    # Outcome shape
    assert outcome["status"] == "ok"  # noqa: S101 pytest assertion
    assert outcome["error"] is None  # noqa: S101 pytest assertion
    res = outcome["result"]
    assert res["formatted"] == "123 Main St, Springfield, IL 62701, USA"  # noqa: S101 pytest assertion
    assert res["lat"] == 39.7817  # noqa: S101 pytest assertion
    assert res["lng"] == -89.6501  # noqa: S101 pytest assertion
    assert res["confidence"] == 0.9  # noqa: S101 pytest assertion
    assert res["alternates_count"] == 0  # noqa: S101 pytest assertion
    # Return value matches outcome result
    assert result["formatted"] == res["formatted"]  # noqa: S101 pytest assertion
    assert result["alternates_count"] == 0  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_outcome_includes_alternates_count_for_ambiguous_result(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    ref = _make_ref(
        alternates=[{"formatted": "A"}, {"formatted": "B"}],
        confidence=0.3,
    )
    geocoder = _StubGeocoder(ref)
    args = GeocodeArgs(query="ambiguous street")

    await geocode_address(
        args,
        geocoder=geocoder,
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S2",
        turn_id="T2",
    )

    rows = log.read("S2")
    outcome = rows[1]
    res = outcome["result"]
    assert res["alternates_count"] == 2  # noqa: S101 pytest assertion
    assert res["confidence"] == 0.3  # noqa: S101 pytest assertion
    # Raw alternates list must NOT appear in logs (invariant 8 PII redaction)
    assert "alternates" not in res  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_outcome_alternates_count_zero_for_high_confidence(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    ref = _make_ref(alternates=[], confidence=0.95)
    geocoder = _StubGeocoder(ref)
    args = GeocodeArgs(query="1 Infinite Loop, Cupertino")

    await geocode_address(
        args,
        geocoder=geocoder,
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S3",
        turn_id="T3",
    )

    rows = log.read("S3")
    outcome = rows[1]
    assert outcome["result"]["alternates_count"] == 0  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_geocoder_error_emits_outcome_error(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    geocoder = _StubGeocoder(ValueError("nominatim down"))
    args = GeocodeArgs(query="bad address")

    result = await geocode_address(
        args,
        geocoder=geocoder,
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S4",
        turn_id="T4",
    )

    rows = log.read("S4")
    assert len(rows) == 2  # noqa: S101 pytest assertion
    requested, outcome = rows
    assert requested["kind"] == "requested"  # noqa: S101 pytest assertion
    assert outcome["kind"] == "outcome"  # noqa: S101 pytest assertion
    assert outcome["status"] == "error"  # noqa: S101 pytest assertion
    assert outcome["error"] == "ValueError"  # noqa: S101 pytest assertion
    assert outcome["result"] is None  # noqa: S101 pytest assertion
    # Return value matches
    assert result["status"] == "error"  # noqa: S101 pytest assertion
    assert result["error"] == "ValueError"  # noqa: S101 pytest assertion
    assert result["result"] is None  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_geocode_error_does_not_leak_query(tmp_path: Path) -> None:
    """An HTTP error message embeds the request URL with the encoded raw query (inv. 8)."""
    raw = "742 Evergreen Terrace, Springfield"
    encoded = quote_plus(raw)
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    leaky = RuntimeError(
        f"Server error '503' for url 'https://nominatim.example/search?q={encoded}' ({raw})"
    )

    result = await geocode_address(
        GeocodeArgs(query=raw),
        geocoder=_StubGeocoder(leaky),
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S5",
        turn_id="T5",
    )

    contents = (tmp_path / "logs" / "S5.jsonl").read_text()
    assert encoded not in contents  # noqa: S101 pytest assertion
    assert raw not in contents  # noqa: S101 pytest assertion
    assert result["error"] == "RuntimeError"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_result_geocode_id_resolves_to_geocoder_ref(tmp_path: Path) -> None:
    """discover_options builds stops from this id, so it must map to the geocoder's ref."""
    ref = _make_ref()
    ledger = GeocodeLedger()

    result = await geocode_address(
        GeocodeArgs(query="123 Main St"),
        geocoder=_StubGeocoder(ref),
        ledger=ledger,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=_FROZEN_CLOCK,
        session_id="S6",
        turn_id="T6",
    )

    assert ledger.get(result["geocode_id"]) == ref  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_error_path_records_nothing_and_returns_no_id(tmp_path: Path) -> None:
    ledger = GeocodeLedger()
    recorded: list[AddressRef] = []
    original_record = ledger.record

    def _spy_record(ref: AddressRef) -> str:
        recorded.append(ref)
        return original_record(ref)

    ledger.record = _spy_record  # type: ignore[method-assign]

    result = await geocode_address(
        GeocodeArgs(query="bad address"),
        geocoder=_StubGeocoder(ValueError("nominatim down")),
        ledger=ledger,
        log=JSONLActionLog(log_dir=tmp_path / "logs"),
        clock=_FROZEN_CLOCK,
        session_id="S7",
        turn_id="T7",
    )

    assert recorded == []  # noqa: S101 pytest assertion
    assert "geocode_id" not in result  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_outcome_row_carries_geocode_id_not_raw_query(tmp_path: Path) -> None:
    raw = "742 Evergreen Terrace, Springfield"
    log = JSONLActionLog(log_dir=tmp_path / "logs")

    result = await geocode_address(
        GeocodeArgs(query=raw),
        geocoder=_StubGeocoder(_make_ref()),
        ledger=GeocodeLedger(),
        log=log,
        clock=_FROZEN_CLOCK,
        session_id="S8",
        turn_id="T8",
    )

    outcome = log.read("S8")[1]
    assert outcome["result"]["geocode_id"] == result["geocode_id"]  # noqa: S101 pytest assertion
    assert raw not in (tmp_path / "logs" / "S8.jsonl").read_text()  # noqa: S101 pytest assertion
