"""discover_options tool — non-gated, emits requested + outcome rows. Spec §7."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, BookingProvider, Clock, GeocoderPort
from agentic_cab.core.types import AddressRef, RideIntent


class DiscoverArgs(BaseModel):
    pickup_address: str
    pickup_lat: float
    pickup_lng: float
    dropoff_address: str
    dropoff_lat: float
    dropoff_lng: float
    party_size: int = 1


async def _stop(geocoder: GeocoderPort, raw: str, lat: float, lng: float) -> AddressRef:
    """Build an AddressRef whose `formatted` is geocoder output, never the model's text.

    lat/lng stay as the model supplied them (they came from an earlier geocode call),
    so the route the user sees and the one the provider prices are the same.
    """
    ref = await geocoder.geocode(raw)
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
