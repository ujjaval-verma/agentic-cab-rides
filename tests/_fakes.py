"""Shared test fakes for port protocols."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

from anthropic import AsyncAnthropic

from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import AGENT_MAX_TOKENS, MODEL_ID
from agentic_cab.core.ports import Clock, ConfirmationRequest, ConfirmationResult
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.discover import DiscoverArgs
from agentic_cab.tools.geocode_ledger import GeocodeLedger

# Coordinates the shared discover fixtures pass for the "A" -> "B" route.
DEFAULT_COORDS: Mapping[str, tuple[float, float]] = {
    "A": (37.7749, -122.4194),
    "B": (37.7849, -122.4094),
}


def api_runtime(stub: Any) -> AnthropicApiRuntime:
    """An `AnthropicApiRuntime` over a sync stub client (`stub.messages.create(...)`).

    The stub is wrapped in an async client whose `messages.create` awaits nothing
    and returns the stub's response, so existing sync `MagicMock` scripts drive
    the async runtime unchanged.
    """

    async def _create(**kwargs: Any) -> Any:
        return stub.messages.create(**kwargs)

    client = cast(AsyncAnthropic, SimpleNamespace(messages=SimpleNamespace(create=_create)))
    return AnthropicApiRuntime(
        client, model=MODEL_ID, system_prompt=SYSTEM_PROMPT, max_tokens=AGENT_MAX_TOKENS
    )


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


class CapturingChannel:
    """ConfirmationChannel fake: approves every request and keeps it in `captured`."""

    def __init__(self, clock: Clock) -> None:
        self.captured: list[ConfirmationRequest] = []
        self._clock = clock

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.captured.append(req)
        return ConfirmationResult(
            approved=True, reason="approved", approved_at=self._clock.now(), approver="spy"
        )


def seed_stops(ledger: GeocodeLedger, *, party_size: int = 1) -> DiscoverArgs:
    """Record the default "A" -> "B" geocoder refs and return DiscoverArgs naming them.

    The refs match what `StubGeocoder` returns for "A" then "B", so summaries read
    `Geocoded #1, Testville` / `Geocoded #2, Testville` at DEFAULT_COORDS.
    """
    ids: list[str] = []
    for n, query in enumerate(("A", "B"), start=1):
        lat, lng = DEFAULT_COORDS[query]
        ids.append(
            ledger.record(
                AddressRef(
                    raw=query,
                    formatted=f"Geocoded #{n}, Testville",
                    lat=lat,
                    lng=lng,
                    confidence=0.95,
                    provider_metadata={"alternates": []},
                )
            )
        )
    return DiscoverArgs(pickup_geocode_id=ids[0], dropoff_geocode_id=ids[1], party_size=party_size)
