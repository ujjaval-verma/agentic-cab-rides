"""NominatimGeocoder — implements GeocoderPort against the Nominatim public API.

Confidence-mapping rationale (spec §10 low-confidence structural signal):
  - Nominatim returns results sorted by `importance` descending (range ~0.0-1.0).
  - If Nominatim returns exactly ONE result, we trust it: confidence = min(importance, 1.0).
  - If Nominatim returns MULTIPLE results whose top importance is below a threshold (0.5),
    we treat the result as ambiguous: confidence = min(top_importance, 0.45).
    This keeps confidence < 0.5, which is the structural low-confidence signal.
    The remaining results (up to 4) populate provider_metadata["alternates"].
  - If Nominatim returns MULTIPLE results whose top importance is >= 0.5, we return the
    top result as high-confidence (confidence = min(importance, 1.0)) with
    provider_metadata={"alternates": []}. Runner-ups are discarded — the structural
    invariant is "low confidence ⇔ non-empty alternates"; high-confidence ALWAYS has
    alternates=[], independent of how many results Nominatim returned.

Throttle (Nominatim ToS — max 1 req/sec):
  - One asyncio.Lock guards the HTTP call, so concurrent misses go one at a time.
  - Inside the lock: if less than 1 s has passed since the last call finished
    (`_last_call_at`), sleep the remainder; then call HTTP and, once it finishes
    (success or failure), record `_last_call_at`. No sleep after. Spacing is thus
    measured from the end of one call to the start of the next, never start to start.
  - The first call, and any call 1 s or more since the last call finished, is
    immediate. Cache hits never touch the throttle.
  - The time source (`monotonic`) and `sleep` are injected (defaults `time.monotonic`
    and `asyncio.sleep`, bound at construction) so tests drive it without real sleeps.
  - The throttle is per instance: every caller sharing one geocoder shares its spacing.

PII: raw query text is never logged. Only the SHA-1 hash prefix is safe to log.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Self

import httpx
import structlog

from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.core.types import AddressRef

_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = "agentic-cab-rides/0.1 (https://github.com/ujjaval-verma/agentic-cab-rides)"
_THROTTLE_SECS = 1.0
_AMBIGUITY_IMPORTANCE_THRESHOLD = 0.5  # below → low-confidence signal
_MAX_ALTERNATES = 4

log = structlog.get_logger(__name__)


class NominatimGeocoder:
    """GeocoderPort implementation backed by the Nominatim public geocoding API.

    Constructor parameters are dependency-injected so tests can pass mocks.

    Args:
        cache: GeocodeCache instance for fixture storage.
        http: httpx.AsyncClient (real or mocked).
        monotonic: seconds source for the throttle (default `time.monotonic`).
        sleep: awaitable sleeper for the throttle (default `asyncio.sleep`).
    """

    def __init__(
        self: Self,
        cache: GeocodeCache,
        http: httpx.AsyncClient,
        *,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._cache = cache
        self._http = http
        self._monotonic: Callable[[], float] = monotonic or time.monotonic
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        self._lock = asyncio.Lock()
        # None until the first HTTP call, so the first call never waits.
        self._last_call_at: float | None = None

    async def geocode(self: Self, query: str) -> AddressRef:
        """Geocode *query*, returning a cached result if available.

        Cache is checked first; on miss a Nominatim request is made,
        results are mapped to AddressRef, the result is cached, and returned.

        Every result is also aliased under its own `formatted` string, so a later
        lookup of geocoder text stays offline and deterministic (inv. 9), whether
        the first hit came from a fixture or HTTP. discover_options no longer makes
        such a lookup: it resolves stops from the session's geocode ledger.
        """
        cached = self._cache.get(query)
        if cached is None:
            cached = await self._fetch(query)
            self._cache.put(query, cached)
        if self._cache.get(cached.formatted) is None:
            self._cache.put(cached.formatted, cached)
        return cached

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _fetch(self: Self, query: str) -> AddressRef:
        """Make a throttled Nominatim HTTP request and map to AddressRef."""
        async with self._lock:
            if self._last_call_at is not None:
                elapsed = self._monotonic() - self._last_call_at
                if elapsed < _THROTTLE_SECS:
                    await self._sleep(_THROTTLE_SECS - elapsed)
            params: dict[str, str] = {
                "q": query,
                "format": "json",
                "addressdetails": "1",
                "limit": str(_MAX_ALTERNATES + 1),
            }
            try:
                response = await self._http.get(
                    _NOMINATIM_URL,
                    params=params,
                    headers={"User-Agent": _USER_AGENT},
                )
            finally:
                # Recorded even when the request fails: a failed request still counts.
                self._last_call_at = self._monotonic()
            response.raise_for_status()
            results: list[dict[str, Any]] = response.json()

        if not results:
            msg = "Nominatim returned no results"
            raise ValueError(msg)

        return self._map(query, results)

    def _map(self: Self, query: str, results: list[dict[str, Any]]) -> AddressRef:
        """Map a Nominatim result list to AddressRef with the confidence formula."""
        top = results[0]
        top_importance: float = float(top.get("importance", 0.5))
        rest = results[1 : _MAX_ALTERNATES + 1]

        formatted: str = str(top["display_name"])
        lat = float(top["lat"])
        lng = float(top["lon"])

        if len(results) > 1 and top_importance < _AMBIGUITY_IMPORTANCE_THRESHOLD:
            # Ambiguous: low-confidence structural signal; non-empty alternates required.
            confidence = min(top_importance, 0.45)
            alternates = [
                {
                    "formatted": str(r["display_name"]),
                    "lat": float(r["lat"]),
                    "lng": float(r["lon"]),
                }
                for r in rest
            ]
        else:
            # Clear winner or single result: high-confidence, alternates MUST be empty.
            # Structural invariant: high-confidence ⇔ alternates=[].
            confidence = min(top_importance, 1.0)
            alternates: list[dict[str, object]] = []

        return AddressRef(
            raw=query,
            formatted=formatted,
            lat=lat,
            lng=lng,
            confidence=confidence,
            provider_metadata={"alternates": alternates},
        )
