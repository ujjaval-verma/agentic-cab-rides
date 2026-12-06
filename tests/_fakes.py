"""Shared test fakes for port protocols."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.core.ports import (
    Clock,
    ConfirmationRequest,
    ConfirmationResult,
    PolicyDecision,
    PolicyRef,
    PolicyRequest,
    confirmation_evidence,
)
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.discover import DiscoverArgs
from agentic_cab.tools.geocode_ledger import GeocodeLedger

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


def approve(req: ConfirmationRequest, clock: Clock, *, approver: str = "spy") -> ConfirmationResult:
    """An approval of ``req`` as shown, with the evidence a real channel would attest.

    The gated tools reject an approval without evidence, so every approving fake uses this.
    """
    at = clock.now()
    return ConfirmationResult(
        approved=True,
        reason="approved",
        approved_at=at,
        approver=approver,
        approver_id=approver,
        channel="scripted",
        evidence=confirmation_evidence(
            req, presented_at=at, decided_at=at, channel="scripted", approver_id=approver
        ),
    )


class CapturingChannel:
    """ConfirmationChannel fake: approves every request and keeps it in `captured`."""

    def __init__(self, clock: Clock) -> None:
        self.captured: list[ConfirmationRequest] = []
        self._clock = clock

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.captured.append(req)
        return approve(req, self._clock)


def _allow(_request: PolicyRequest) -> PolicyDecision:
    return PolicyDecision(decision="allow")


class StubPolicy:
    """PolicyPort fake: `decide` answers every request, rides and cancels alike."""

    ref = PolicyRef(policy_id="test-policy", version=7, content_hash="test-hash")

    def __init__(self, decide: Callable[[PolicyRequest], PolicyDecision] = _allow) -> None:
        self._decide = decide

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        return self._decide(request)


ALLOW_ALL = StubPolicy()


class LogFailingOnExecuted(JSONLActionLog):
    """Raises when the `executed` row is emitted; every other row is written."""

    def emit(self, row: dict[str, Any]) -> None:
        if row["kind"] == "executed":
            raise OSError("disk full")
        super().emit(row)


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
