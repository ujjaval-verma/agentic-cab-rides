"""Shared test fakes for port protocols."""

from __future__ import annotations

from collections.abc import Mapping

from agentic_cab.core.types import AddressRef

# Coordinates the shared discover fixtures pass for the "A" -> "B" route.
DEFAULT_COORDS: Mapping[str, tuple[float, float]] = {
    "A": (37.7749, -122.4194),
    "B": (37.7849, -122.4094),
}


class StubGeocoder:
    """GeocoderPort fake: returns `Geocoded #<n>, Testville` for the n-th call.

    lat/lng come from `coords` (query -> (lat, lng)), so they agree with what a test
    passes to discover_options; an unknown query raises LookupError. Pass `error` to
    make every call raise it instead. `calls` records each query.
    """

    def __init__(
        self,
        *,
        coords: Mapping[str, tuple[float, float]] = DEFAULT_COORDS,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._coords = coords
        self._error = error

    async def geocode(self, query: str) -> AddressRef:
        self.calls.append(query)
        if self._error is not None:
            raise self._error
        lat, lng = self._coords[query]
        return AddressRef(
            raw=query,
            formatted=f"Geocoded #{len(self.calls)}, Testville",
            lat=lat,
            lng=lng,
            confidence=0.95,
            provider_metadata={"alternates": []},
        )
