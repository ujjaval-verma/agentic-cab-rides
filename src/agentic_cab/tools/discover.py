"""discover_options tool — non-gated, emits requested + outcome rows. Spec §7.

Route stops come only from the session's `GeocodeLedger`: the model passes the
opaque `geocode_id`s that `geocode_address` returned, never address text or
coordinates. So the formatted text and lat/lng in `RideIntent`, the fingerprinted
option snapshot and the gate summary are all the geocoder's own output, and this
tool makes no geocoder or network call (invariant 9).
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import BaseModel

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, BookingProvider, Clock
from agentic_cab.core.types import RideIntent
from agentic_cab.tools.geocode_ledger import GeocodeLedger

DESCRIPTION: Final[str] = (
    "Find available ride options for a pickup→dropoff intent. Pass the geocode_id "
    "that geocode_address returned for each stop — never address text or coordinates."
)

UNKNOWN_GEOCODE_ID: Final[str] = "UnknownGeocodeId"
_UNKNOWN_GEOCODE_ID_HINT: Final[str] = (
    "That geocode_id was not issued in this session; "
    "call geocode_address for this stop and pass its geocode_id to discover_options."
)


class DiscoverArgs(BaseModel):
    # Default extra="ignore": stray model keys (e.g. pickup_address) are dropped, not
    # rejected, because run_turn does not catch handler exceptions.
    pickup_geocode_id: str
    dropoff_geocode_id: str
    party_size: int = 1


async def discover_options(
    args: DiscoverArgs,
    *,
    provider: BookingProvider,
    ledger: GeocodeLedger,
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
            # Opaque ids and party_size only; no address text (invariant 8).
            "args": args.model_dump(),
            "actor": "agent",
        }
    )
    pickup = ledger.get(args.pickup_geocode_id)
    dropoff = ledger.get(args.dropoff_geocode_id)
    if pickup is None or dropoff is None:
        log.emit(
            {
                "ts": clock.now().isoformat(),
                "session_id": session_id,
                "action_id": action_id,
                "kind": "outcome",
                "tool": "discover_options",
                "status": "error",
                "result": None,
                "error": UNKNOWN_GEOCODE_ID,
            }
        )
        return {
            "status": "error",
            "result": None,
            "error": UNKNOWN_GEOCODE_ID,
            "hint": _UNKNOWN_GEOCODE_ID_HINT,
        }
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
