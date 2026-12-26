"""Pydantic v2 contracts shared across all layers. See spec §4."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt


class Money(BaseModel):
    """Integer cents only. No floats for money — spec §4 + CLAUDE.md invariant 10."""

    model_config = ConfigDict(frozen=True)
    amount_cents: StrictInt
    currency: str


ConfirmationChannelKind = Literal["cli", "web", "scripted"]


class ConfirmationDetails(BaseModel):
    """What the approver was shown, when, through which channel and by whom.

    Logged on the ``verified`` row; the tool re-derives the hash and fingerprint from what
    it sent and executes only if they match (invariants 2 and 3). The summary itself is
    hashed, never logged (invariant 8).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    presented_payload_hash: str  # sha256 of the canonical request handed to the channel
    option_fingerprint: str  # the request fingerprint the approver saw
    displayed_price: Money  # confirm: the option price; cancel: the quoted fee
    presented_at: AwareDatetime
    decided_at: AwareDatetime
    channel: ConfirmationChannelKind
    approver_id: str | None  # server-issued principal; None unless approved


# Why microcents and not cents: a single model call costs a fraction of a cent, so
# integer cents would round nearly every call to zero and the ledger would report 0.
# Microcents (1 cent = 1_000_000 microcents) keep the arithmetic exact and integer —
# this honours CLAUDE.md invariant 10 rather than carving a float exception into it.
# Conversion to Money happens only at a render boundary, after summing.
CostBasis = Literal["api_equivalent", "billed"]


class LLMCall(BaseModel):
    """One model API call, priced. Cost is integer microcents — see CLAUDE.md invariant 10.

    `cost_basis` says what the cost means: "billed" is money charged per token (API key);
    "api_equivalent" is the API list price applied to tokens a flat-rate subscription used.
    """

    model_config = ConfigDict(frozen=True)
    provider: str
    model: str
    input_tokens: StrictInt
    output_tokens: StrictInt
    cache_read_input_tokens: StrictInt = 0
    cache_creation_input_tokens: StrictInt = 0
    cost_microcents: StrictInt
    latency_ms: StrictInt
    cost_basis: CostBasis


class AddressRef(BaseModel):
    model_config = ConfigDict(frozen=True)
    raw: str
    formatted: str
    lat: float
    lng: float
    confidence: float  # [0.0, 1.0]; <0.5 is the bad-address signal (P2/P3)
    provider_metadata: dict[str, object] = Field(default_factory=dict)
    # Low-confidence structural signal (spec §10): confidence < 0.5 AND
    # provider_metadata["alternates"] is a non-empty list of candidate dicts.
    # High-confidence results have provider_metadata={"alternates": []} (present, empty).


class RideIntent(BaseModel):
    kind: Literal["ride"] = "ride"
    pickup: AddressRef
    dropoff: AddressRef
    when: Literal["now"] | datetime
    party_size: int = 1
    vehicle_class_preference: list[str] | None = None


class AppointmentIntent(BaseModel):
    kind: Literal["appointment"] = "appointment"
    subject: str  # e.g. "GP check-up"
    earliest_at: datetime
    latest_at: datetime
    location: AddressRef


Intent = Annotated[
    RideIntent | AppointmentIntent,
    Field(discriminator="kind"),
]


class RouteStop(BaseModel):
    """Log-safe stop: {formatted, lat, lng} only, never `raw` (invariant 8)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    formatted: str
    lat: float
    lng: float


class RideRoute(BaseModel):
    """Route copied into the fingerprinted option snapshot.

    The confirmation summary is rendered from this, so what the human approves is
    covered by the fingerprint check (invariant 3).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    pickup: RouteStop
    dropoff: RouteStop
    when: Literal["now"] | datetime
    party_size: int


class RideOptionDetails(BaseModel):
    kind: Literal["ride"] = "ride"
    vehicle_class: str  # "uberx" | "comfort" | "uberxl" | "black" — P1 only ships uberx
    capacity: int
    # None keeps legacy construction sites and stored Booking.summary rows loadable;
    # confirm_booking fails closed on a ride draft without a route.
    route: RideRoute | None = None
    # The multiplier already applied to the option's price. None means unknown, which a
    # policy with a surge cap treats as a violation.
    surge_multiplier: Decimal | None = None


class AppointmentOptionDetails(BaseModel):
    kind: Literal["appointment"] = "appointment"
    clinic: str
    slot_at: datetime
    specialty: str


OptionDetails = Annotated[
    RideOptionDetails | AppointmentOptionDetails,
    Field(discriminator="kind"),
]


class Option(BaseModel):
    model_config = ConfigDict(frozen=True)
    option_id: str
    provider: str
    title: str
    price: Money
    eta_seconds: int | None
    when: datetime | None
    details: OptionDetails
    provider_metadata: dict[str, object] = Field(default_factory=dict)
    expires_at: datetime


VehicleClass = Literal["uberx", "comfort", "uberxl", "black"]


class BookingStatus(StrEnum):
    """The single booking-status vocabulary shared by every layer.

    A ``StrEnum`` so members compare equal to their string values and JSON-serialise
    unchanged (canonical JSON, action-log rows, SQLite ``bookings.status``).
    """

    REQUESTED = "requested"
    MATCHED = "matched"
    DRIVER_ARRIVING = "driver_arriving"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_STATUSES: frozenset[BookingStatus] = frozenset(
    {BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.FAILED}
)

# Lifecycle rank of each status. A ride only moves to a higher rank; every terminal
# status shares the top rank, so no terminal status ever moves to another.
_STATUS_RANK: dict[BookingStatus, int] = {
    BookingStatus.REQUESTED: 0,
    BookingStatus.MATCHED: 1,
    BookingStatus.DRIVER_ARRIVING: 2,
    BookingStatus.IN_PROGRESS: 3,
    **dict.fromkeys(TERMINAL_STATUSES, 4),
}


def is_forward_transition(current: BookingStatus, reported: BookingStatus) -> bool:
    """Whether moving from ``current`` to ``reported`` advances the ride lifecycle."""
    return _STATUS_RANK[reported] > _STATUS_RANK[current]


class Draft(BaseModel):
    model_config = ConfigDict(frozen=True)
    draft_id: str
    option_snapshot: Option
    fingerprint: str
    created_at: datetime
    expires_at: datetime
    intent_snapshot: Intent | None = None  # populated by provider.prepare(); used for re-quote


class BookingEvent(BaseModel):
    ts: datetime
    kind: str
    payload: dict[str, object]


class CancellationInfo(BaseModel):
    cancelled_at: datetime
    fee: Money | None
    reason: str | None


class Booking(BaseModel):
    booking_id: str
    draft_id: str
    status: BookingStatus
    provider: str
    summary: Option
    created_at: AwareDatetime | None = None
    events: list[BookingEvent] = Field(default_factory=list[BookingEvent])
    cancellation: CancellationInfo | None = None


class CancelQuote(BaseModel):
    """A cancel the policy allows, at ``fee``, for the status the booking had when quoted."""

    model_config = ConfigDict(frozen=True)
    booking_id: str
    fee: Money
    status_at_quote: BookingStatus


NotCancellableReason = Literal["ride_in_progress", "completed", "already_terminal"]


class NotCancellable(BaseModel):
    """A cancel the policy refuses. A quote outcome, not an error: quoting never raises."""

    model_config = ConfigDict(frozen=True)
    booking_id: str
    status_at_quote: BookingStatus
    reason: NotCancellableReason
