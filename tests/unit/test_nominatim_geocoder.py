"""Unit tests for NominatimGeocoder — spec §10, CLAUDE.md invariant 8.

Uses AsyncMock to avoid real HTTP calls. The cache is backed by a tmp dir.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.adapters.geocoding.nominatim import NominatimGeocoder
from agentic_cab.core.ports import GeocoderPort
from agentic_cab.core.types import AddressRef
from tests.unit._fake_clock import FakeClock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_USER_AGENT = "agentic-cab-rides/0.1 (https://github.com/ujjaval-verma/agentic-cab-rides)"

_SINGLE_RESULT = [
    {
        "display_name": "Market St & Powell St, San Francisco, CA 94102, USA",
        "lat": "37.7836",
        "lon": "-122.4088",
        "importance": 0.87,
        "address": {"road": "Market St", "city": "San Francisco"},
    }
]

_MULTI_RESULT = [
    {
        "display_name": "123 Main St, Springfield, IL 62701, USA",
        "lat": "39.7817",
        "lon": "-89.6501",
        "importance": 0.42,
        "address": {"road": "Main St", "city": "Springfield"},
    },
    {
        "display_name": "123 Main Street, Anytown, CA 90210, USA",
        "lat": "34.0522",
        "lon": "-118.2437",
        "importance": 0.40,
        "address": {"road": "Main Street", "city": "Anytown"},
    },
    {
        "display_name": "123 Main Ave, Smallville, KS 67505, USA",
        "lat": "37.5631",
        "lon": "-97.3303",
        "importance": 0.38,
        "address": {"road": "Main Ave", "city": "Smallville"},
    },
]

_MULTI_RESULT_HIGH_IMPORTANCE = [
    {
        "display_name": "Golden Gate Bridge, San Francisco, CA, USA",
        "lat": "37.8199",
        "lon": "-122.4783",
        "importance": 0.85,
        "address": {"bridge": "Golden Gate Bridge", "city": "San Francisco"},
    },
    {
        "display_name": "Golden Gate Park, San Francisco, CA, USA",
        "lat": "37.7694",
        "lon": "-122.4862",
        "importance": 0.78,
        "address": {"leisure": "park", "city": "San Francisco"},
    },
    {
        "display_name": "Golden Gate Avenue, San Francisco, CA, USA",
        "lat": "37.7810",
        "lon": "-122.4310",
        "importance": 0.72,
        "address": {"road": "Golden Gate Avenue", "city": "San Francisco"},
    },
]


def _make_http_mock(json_data: list[dict[str, Any]]) -> AsyncMock:
    """Return an httpx.AsyncClient mock whose .get() returns *json_data*."""
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value=json_data)

    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    return client


def _make_geocoder(
    tmp_path: Path,
    http: AsyncMock,
    clock: FakeClock | None = None,
) -> NominatimGeocoder:
    """A geocoder on a fake clock and sleeper, so no test ever waits on the throttle."""
    clock = clock or FakeClock()
    cache = GeocodeCache(cache_dir=tmp_path)
    return NominatimGeocoder(cache=cache, http=http, monotonic=clock.monotonic, sleep=clock.sleep)


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


def test_isinstance_geocoder_port(tmp_path: Path) -> None:
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)
    assert isinstance(g, GeocoderPort)  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# Cache-first behaviour
# ---------------------------------------------------------------------------


def test_cache_hit_avoids_http_call(tmp_path: Path) -> None:
    """On a cache hit the HTTP client is never called."""
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)
    # Pre-populate cache
    cached = AddressRef(
        raw="Market & Powell, San Francisco",
        formatted="Market St & Powell St, San Francisco, CA 94102, USA",
        lat=37.7836,
        lng=-122.4088,
        confidence=0.95,
        provider_metadata={"alternates": []},
    )
    g._cache.put("Market & Powell, San Francisco", cached)

    result = asyncio.run(g.geocode("Market & Powell, San Francisco"))

    http.get.assert_not_called()
    assert result == cached  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# Cache miss → HTTP call
# ---------------------------------------------------------------------------


def test_cache_miss_triggers_exactly_one_http_call(tmp_path: Path) -> None:
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)

    asyncio.run(g.geocode("Market & Powell, San Francisco"))

    assert http.get.call_count == 1  # noqa: S101 pytest assertion


def test_user_agent_header_is_set(tmp_path: Path) -> None:
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)

    asyncio.run(g.geocode("Market & Powell, San Francisco"))

    call_kwargs = http.get.call_args
    headers = (
        call_kwargs.kwargs.get("headers") or call_kwargs.args[1]
        if len(call_kwargs.args) > 1
        else {}
    )
    if not headers:
        # headers may be a keyword argument
        headers = call_kwargs.kwargs.get("headers", {})
    assert headers.get("User-Agent") == _USER_AGENT  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# Nominatim response → AddressRef mapping
# ---------------------------------------------------------------------------


def test_single_result_maps_to_high_confidence_address_ref(tmp_path: Path) -> None:
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)

    result = asyncio.run(g.geocode("Market & Powell, San Francisco"))

    assert result.formatted == _SINGLE_RESULT[0]["display_name"]  # noqa: S101 pytest assertion
    assert result.lat == pytest.approx(37.7836)  # noqa: S101 pytest assertion
    assert result.lng == pytest.approx(-122.4088)  # noqa: S101 pytest assertion
    assert result.confidence >= 0.5, "single high-importance result should be high-confidence"  # noqa: S101 pytest assertion
    assert result.provider_metadata == {"alternates": []}  # noqa: S101 pytest assertion


def test_multi_result_maps_to_low_confidence_with_alternates(tmp_path: Path) -> None:
    http = _make_http_mock(_MULTI_RESULT)
    g = _make_geocoder(tmp_path, http)

    result = asyncio.run(g.geocode("123 Main St"))

    # Top result is chosen as the primary
    assert result.formatted == _MULTI_RESULT[0]["display_name"]  # noqa: S101 pytest assertion
    # Low-confidence structural signal
    assert result.confidence < 0.5  # noqa: S101 pytest assertion
    alternates = result.provider_metadata.get("alternates")
    assert isinstance(alternates, list)  # noqa: S101 pytest assertion
    assert len(alternates) >= 2  # noqa: S101 pytest assertion


def test_multi_result_high_importance_returns_empty_alternates(tmp_path: Path) -> None:
    """High-confidence results ALWAYS have alternates=[], even when Nominatim returns many.

    Structural invariant: low confidence ⇔ non-empty alternates. High-confidence results
    must never populate alternates regardless of how many runner-ups Nominatim returned.
    """
    http = _make_http_mock(_MULTI_RESULT_HIGH_IMPORTANCE)
    g = _make_geocoder(tmp_path, http)

    result = asyncio.run(g.geocode("Golden Gate"))

    assert result.confidence >= 0.5, "top importance 0.85 should yield high-confidence"  # noqa: S101 pytest assertion
    assert result.provider_metadata == {"alternates": []}, (  # noqa: S101 pytest assertion
        "high-confidence result must always have alternates=[] "
        f"regardless of runner-up count; got {result.provider_metadata}"
    )


def test_result_is_written_to_cache_after_http_call(tmp_path: Path) -> None:
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)

    asyncio.run(g.geocode("Market & Powell, San Francisco"))

    # Second call should hit cache, not HTTP
    http.get.reset_mock()
    asyncio.run(g.geocode("Market & Powell, San Francisco"))
    http.get.assert_not_called()


def test_formatted_string_is_cached_as_alias_after_http_call(tmp_path: Path) -> None:
    """discover_options re-geocodes the formatted string; that lookup must stay offline."""
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http)

    first = asyncio.run(g.geocode("Market & Powell, San Francisco"))

    http.get.reset_mock()
    again = asyncio.run(g.geocode(first.formatted))
    http.get.assert_not_called()
    assert again.formatted == first.formatted  # noqa: S101 pytest assertion


def test_formatted_string_is_cached_as_alias_after_seed_hit(tmp_path: Path) -> None:
    """A read-only fixture hit also aliases its formatted string in the writable layer."""
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    seed = GeocodeCache(cache_dir=seed_dir)
    ref = AddressRef(
        raw="Market & Powell",
        formatted="Market St & Powell St, San Francisco, CA 94102, USA",
        lat=37.7836,
        lng=-122.4088,
        confidence=0.87,
        provider_metadata={"alternates": []},
    )
    seed.put("Market & Powell", ref)
    http = _make_http_mock(_SINGLE_RESULT)
    g = NominatimGeocoder(
        cache=GeocodeCache(cache_dir=tmp_path / "rw", read_only_dirs=(seed_dir,)), http=http
    )

    asyncio.run(g.geocode("Market & Powell"))
    asyncio.run(g.geocode(ref.formatted))

    http.get.assert_not_called()


# ---------------------------------------------------------------------------
# Throttle — sleep only when the next call is < 1 s after the last one
# ---------------------------------------------------------------------------


def test_no_test_patches_nominatim_asyncio_sleep() -> None:
    """Throttle waits are injected (`sleep=`), never patched in as `asyncio.sleep`."""
    needle = "nominatim." + "asyncio.sleep"  # split so this file does not match itself
    tests_dir = Path(__file__).resolve().parents[1]
    offenders = [
        str(path.relative_to(tests_dir))
        for path in sorted(tests_dir.rglob("*.py"))
        if needle in path.read_text(encoding="utf-8")
    ]
    assert offenders == []  # noqa: S101 pytest assertion


def test_first_miss_never_sleeps(tmp_path: Path) -> None:
    clock = FakeClock()
    g = _make_geocoder(tmp_path, _make_http_mock(_SINGLE_RESULT), clock)

    asyncio.run(g.geocode("query alpha"))

    assert clock.sleeps == []  # noqa: S101 pytest assertion


def test_second_miss_within_one_second_sleeps_the_remainder(tmp_path: Path) -> None:
    clock = FakeClock()
    g = _make_geocoder(tmp_path, _make_http_mock(_SINGLE_RESULT), clock)

    async def run() -> None:
        await g.geocode("query alpha")
        clock.now += 0.3
        await g.geocode("query beta")

    asyncio.run(run())

    assert clock.sleeps == [pytest.approx(0.7)]  # noqa: S101 pytest assertion


def test_miss_more_than_one_second_after_the_last_does_not_sleep(tmp_path: Path) -> None:
    clock = FakeClock()
    g = _make_geocoder(tmp_path, _make_http_mock(_SINGLE_RESULT), clock)

    async def run() -> None:
        await g.geocode("query alpha")
        clock.now += 1.5
        await g.geocode("query beta")

    asyncio.run(run())

    assert clock.sleeps == []  # noqa: S101 pytest assertion


def test_concurrent_misses_are_serialised_and_the_second_sleeps(tmp_path: Path) -> None:
    """Two misses racing via gather go one at a time; the second waits out the second."""
    clock = FakeClock()
    http = _make_http_mock(_SINGLE_RESULT)
    call_times: list[float] = []
    original_get = http.get

    async def timed_get(*args: object, **kwargs: object) -> object:
        call_times.append(clock.now)
        await asyncio.sleep(0)  # yield inside the lock so the other miss can contend
        return await original_get(*args, **kwargs)

    http.get = AsyncMock(side_effect=timed_get)
    g = _make_geocoder(tmp_path, http, clock)

    async def run() -> None:
        await asyncio.gather(g.geocode("query alpha"), g.geocode("query beta"))

    asyncio.run(run())

    assert clock.sleeps == [pytest.approx(1.0)]  # noqa: S101 pytest assertion
    assert call_times[1] - call_times[0] == pytest.approx(1.0)  # noqa: S101 pytest assertion


def test_cache_hits_never_touch_the_throttle(tmp_path: Path) -> None:
    clock = FakeClock()
    http = _make_http_mock(_SINGLE_RESULT)
    g = _make_geocoder(tmp_path, http, clock)

    async def run() -> None:
        await g.geocode("query alpha")
        clock.now += 0.1
        await g.geocode("query alpha")
        await g.geocode("query alpha")

    asyncio.run(run())

    assert clock.sleeps == []  # noqa: S101 pytest assertion
    assert http.get.call_count == 1  # noqa: S101 pytest assertion
