"""discover_options tool — non-gated, emits requested + outcome rows. Spec §7."""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, BookingProvider, Clock, GeocoderPort
from agentic_cab.core.types import AddressRef, RideIntent

# Max distance between where the address text geocodes and the coordinates the model
# supplied. Beyond this the summary would name one place while another is priced.
GEOCODE_MATCH_TOLERANCE_M = 300.0
_EARTH_RADIUS_M = 6_371_000.0


class GeocodeMismatchError(ValueError):
    """Address text geocodes too far from the supplied lat/lng.

    The message carries only the distance, never the address text (invariant 8).
    """


class DiscoverArgs(BaseModel):
    pickup_address: str
    pickup_lat: float
    pickup_lng: float
    dropoff_address: str
    dropoff_lat: float
    dropoff_lng: float
    party_size: int = 1


def _distance_m(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    """Great-circle (haversine) distance in metres."""
    phi1 = math.radians(a_lat)
    phi2 = math.radians(b_lat)
    dphi = math.radians(b_lat - a_lat)
    dlambda = math.radians(b_lng - a_lng)
    h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(h))


async def _stop(geocoder: GeocoderPort, raw: str, lat: float, lng: float) -> AddressRef:
    """Build an AddressRef whose `formatted` is geocoder output, never the model's text.

    lat/lng stay as the model supplied them (they came from an earlier geocode call),
    so the route the user sees and the one the provider prices are the same. If the
    text geocodes further than GEOCODE_MATCH_TOLERANCE_M from them, raise
    GeocodeMismatchError rather than pair one place's name with another's coordinates.
    """
    ref = await geocoder.geocode(raw)
    distance = _distance_m(ref.lat, ref.lng, lat, lng)
    if distance > GEOCODE_MATCH_TOLERANCE_M:
        raise GeocodeMismatchError(f"geocoded point is {distance:.0f} m from supplied lat/lng")
    return AddressRef(
        raw=raw,
        formatted=ref.formatted,
        lat=lat,
        lng=lng,
        confidence=1.0,
        provider_metadata={"alternates": []},
    )


async def discover_options(
    args: DiscoverArgs,
    *,
    provider: BookingProvider,
    geocoder: GeocoderPort,
    log: ActionLog,
    clock: Clock,
    session_id: str,
    turn_id: str,
) -> dict[str, Any]:
    action_id = new_action_id()
    log.emit(
        {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "turn_id": turn_id,
            "action_id": action_id,
            "kind": "requested",
            "tool": "discover_options",
            "args": args.model_dump(),
            "actor": "agent",
        }
    )
    try:
        pickup = await _stop(geocoder, args.pickup_address, args.pickup_lat, args.pickup_lng)
        dropoff = await _stop(geocoder, args.dropoff_address, args.dropoff_lat, args.dropoff_lng)
    except Exception as exc:
        # str(exc) can echo the raw (URL-encoded) query; log the type only (inv. 8).
        error = type(exc).__name__
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "outcome",
                "tool": "discover_options",
                "status": "error",
                "result": None,
                "error": error,
            }
        )
        return {"status": "error", "result": None, "error": error}
    intent = RideIntent(pickup=pickup, dropoff=dropoff, when="now", party_size=args.party_size)
    options = await provider.discover(intent)
    payload: dict[str, Any] = {"options": [o.model_dump(mode="json") for o in options]}
    log.emit(
        {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "action_id": action_id,
            "kind": "outcome",
            "tool": "discover_options",
            "status": "ok",
            "result": payload,
            "error": None,
        }
    )
    return payload
