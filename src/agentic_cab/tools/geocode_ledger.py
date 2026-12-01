"""Session-scoped ledger of geocoder results, keyed by opaque `geocode_id`.

`geocode_address` records every `AddressRef` it returns; `discover_options` looks
route stops up by id. The model only ever carries the id between the two calls, so
the formatted text and coordinates that reach `RideIntent` (and the gate) are the
geocoder's own output, never model-supplied arguments.

Process memory only, one instance per session (invariant 7: not SQLite, and not a
flat-file artifact either; after a restart the model re-geocodes).
"""

from __future__ import annotations

from agentic_cab.core.ids import new_geocode_id
from agentic_cab.core.types import AddressRef


class GeocodeLedger:
    """In-memory map from `geocode_id` to the exact `AddressRef` the geocoder returned."""

    def __init__(self) -> None:
        self._refs: dict[str, AddressRef] = {}

    def record(self, ref: AddressRef) -> str:
        """Store `ref` under a fresh ULID and return that id."""
        geocode_id = new_geocode_id()
        self._refs[geocode_id] = ref
        return geocode_id

    def get(self, geocode_id: str) -> AddressRef | None:
        """Return the recorded ref, or None if this session never minted the id."""
        return self._refs.get(geocode_id)
