"""Shared test fakes for port protocols."""

from __future__ import annotations

from agentic_cab.core.types import AddressRef


class StubGeocoder:
    """GeocoderPort fake: returns `Geocoded #<n>, Testville` for the n-th call.

    Pass `error` to make every call raise it instead. `calls` records each query.
    """

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._error = error

    async def geocode(self, query: str) -> AddressRef:
        self.calls.append(query)
        if self._error is not None:
            raise self._error
        return AddressRef(
            raw=query,
            formatted=f"Geocoded #{len(self.calls)}, Testville",
            lat=0.0,
            lng=0.0,
            confidence=0.95,
            provider_metadata={"alternates": []},
        )
