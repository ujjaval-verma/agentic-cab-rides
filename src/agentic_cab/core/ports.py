"""All port Protocols. Adapters depend on this; the agent never imports an adapter directly.

See spec §3 (layers), §5 (BookingProvider), §6 (ConfirmationChannel), §10 (GeocoderPort),
§10a (StateStore). `ModelRuntime` is the model "brain" the agent drives.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar, Literal, Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictInt, model_validator

from agentic_cab.core.fingerprint import presented_payload_hash
from agentic_cab.core.types import (
    AddressRef,
    Booking,
    BookingEvent,
    BookingStatus,
    CancelQuote,
    ConfirmationChannelKind,
    ConfirmationDetails,
    Draft,
    Intent,
    LLMCall,
    Money,
    NotCancellable,
    Option,
)

# ---------- BookingProvider ----------


@runtime_checkable
class BookingProvider(Protocol):
    name: str
    supported_intent_kinds: ClassVar[set[str]]

    async def discover(self: Self, intent: Intent) -> list[Option]: ...

    async def prepare(self: Self, option_id: str) -> Draft: ...

    async def confirm(self: Self, draft: Draft, idempotency_key: str) -> Booking: ...

    async def track(self: Self, booking: Booking) -> Booking: ...

    async def cancel(self: Self, booking: Booking, idempotency_key: str) -> Booking: ...

    async def quote_cancel_fee(self: Self, booking: Booking) -> CancelQuote | NotCancellable:
        """Quote a cancel. Not-cancellable is an outcome, never a raise."""
        ...


# ---------- ConfirmationChannel ----------


class ConfirmationRequest(BaseModel):
    """What the human is asked to approve. ``displayed_price`` is the option price for a
    confirm and the quoted fee for a cancel."""

    subject_id: str
    subject_kind: Literal["draft", "booking"]
    summary: str
    fingerprint: str
    displayed_price: Money
    expires_at: datetime


class ConfirmationResult(BaseModel):
    """Outcome of a gate decision, logged verbatim on the `verified` row.

    `approver_id` is a server-issued principal identifier (never client-supplied);
    it is None unless approved. `channel` names the gate surface that decided.
    Both default to None so ad-hoc test channels stay valid; every real channel
    fills `channel` and, on approval, `approver_id`.

    `evidence` attests to the request handed to the channel. It defaults to None so a fake that
    never approves stays valid; the gated tools reject an approval without it.
    """

    approved: bool
    reason: Literal["approved", "declined", "expired", "timeout"]
    approved_at: datetime | None
    approver: str | None
    approver_id: str | None = None
    channel: ConfirmationChannelKind | None = None
    evidence: ConfirmationDetails | None = None


def confirmation_evidence(
    req: ConfirmationRequest,
    *,
    presented_at: datetime,
    decided_at: datetime,
    channel: ConfirmationChannelKind,
    approver_id: str | None,
) -> ConfirmationDetails:
    """Build the evidence for ``req``, the request handed to the channel. The one place the
    hash rule is applied."""
    return ConfirmationDetails(
        presented_payload_hash=presented_payload_hash(req),
        option_fingerprint=req.fingerprint,
        displayed_price=req.displayed_price,
        presented_at=presented_at,
        decided_at=decided_at,
        channel=channel,
        approver_id=approver_id,
    )


@dataclass
class PendingConfirmationRecord:
    """Row returned by list_pending_confirmations — includes the original session_id."""

    session_id: str
    request: ConfirmationRequest


@runtime_checkable
class ConfirmationChannel(Protocol):
    async def request(self: Self, req: ConfirmationRequest) -> ConfirmationResult: ...


# ---------- PolicyPort ----------


class PolicyReason(StrEnum):
    """Why a policy did not simply allow a ride. Codes only, so no address can leak (inv. 8)."""

    OVER_RIDE_CAP = "over_ride_cap"
    OVER_DAILY_CAP = "over_daily_cap"
    OVER_SURGE_CAP = "over_surge_cap"
    OUTSIDE_TIME_WINDOW = "outside_time_window"
    OUTSIDE_GEOFENCE = "outside_geofence"
    CURRENCY_MISMATCH = "currency_mismatch"


class PolicyRef(BaseModel):
    """Which policy is in force. ``content_hash`` changes with any rule, bumped version or not."""

    model_config = ConfigDict(frozen=True)
    policy_id: str
    version: int
    content_hash: str


class GeoPoint(BaseModel):
    model_config = ConfigDict(frozen=True)
    lat: float
    lng: float


class RidePolicyRequest(BaseModel):
    """A ride about to be put to the human. ``spent_today_cents`` excludes this ride."""

    model_config = ConfigDict(frozen=True)
    price: Money
    spent_today_cents: StrictInt
    pickup_at: AwareDatetime
    surge_multiplier: Decimal | None
    pickup: GeoPoint
    dropoff: GeoPoint


class CancelPolicyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)
    booking_id: str


PolicyRequest = RidePolicyRequest | CancelPolicyRequest


class PolicyDecision(BaseModel):
    """``escalate`` means the human must be shown the reasons before deciding."""

    model_config = ConfigDict(frozen=True)
    decision: Literal["allow", "deny", "escalate"]
    reasons: tuple[PolicyReason, ...] = ()

    @model_validator(mode="after")
    def _only_allow_has_no_reason(self: Self) -> Self:
        if (self.decision == "allow") == bool(self.reasons):
            raise ValueError("deny and escalate need a reason; allow has none")
        return self


@runtime_checkable
class PolicyPort(Protocol):
    @property
    def ref(self: Self) -> PolicyRef: ...

    def evaluate(self: Self, request: PolicyRequest) -> PolicyDecision: ...


# ---------- Clock ----------


@runtime_checkable
class Clock(Protocol):
    def now(self: Self) -> datetime: ...

    def monotonic_ns(self: Self) -> int: ...


# ---------- ActionLog ----------


@runtime_checkable
class ActionLog(Protocol):
    def emit(self: Self, row: dict[str, Any]) -> None: ...

    def read(self: Self, session_id: str) -> list[dict[str, Any]]: ...


# ---------- StateStore ----------


class ClaimResult(BaseModel):
    status: Literal["new", "recalled", "in_progress"]
    booking_id: str | None = None  # populated only when status == "recalled"; caller re-fetches


@runtime_checkable
class StateStore(Protocol):
    # Drafts
    def put_draft(self: Self, draft: Draft) -> None: ...

    def get_draft(self: Self, draft_id: str) -> Draft | None: ...

    def consume_draft(self: Self, draft_id: str, at: datetime) -> bool: ...

    def get_draft_consumed_at(self: Self, draft_id: str) -> datetime | None: ...

    # Bookings
    def put_booking(self: Self, booking: Booking) -> None: ...

    def get_booking(self: Self, booking_id: str) -> Booking | None: ...

    def update_booking_status(
        self: Self,
        booking_id: str,
        status: BookingStatus,
        event: BookingEvent,
        *,
        expected_status: BookingStatus | None = None,
    ) -> bool:
        """Set status + append ``event`` atomically; with ``expected_status``, a
        compare-and-set. Returns whether the row changed (event written only then)."""
        ...

    def list_active_bookings(self: Self) -> list[Booking]: ...

    def booked_cents_since(self: Self, since: datetime, currency: str) -> int:
        """Total price of the bookings made from ``since`` on, less cancelled and failed ones."""
        ...

    # Idempotency
    def claim_or_recall(
        self: Self, key: str, scope: Literal["confirm", "cancel"]
    ) -> ClaimResult: ...

    def finalize_idempotency(self: Self, key: str, booking: Booking) -> None: ...

    def release_claim(self: Self, key: str, scope: Literal["confirm", "cancel"]) -> None: ...

    # Intent-bound idempotency (cross-session)
    def find_active_booking_by_intent_hash(self: Self, intent_hash_hex: str) -> Booking | None: ...

    def count_terminal_bookings_by_intent_hash(self: Self, intent_hash_hex: str) -> int: ...

    def set_booking_intent_hash(self: Self, booking_id: str, intent_hash_hex: str) -> None: ...

    # Pending confirmations (restart-survival)
    def put_pending_confirmation(
        self: Self,
        subject_id: str,
        session_id: str,
        request_json: str,
        expires_at: datetime,
    ) -> None: ...

    def pop_pending_confirmation(self: Self, subject_id: str) -> ConfirmationRequest | None: ...

    def list_pending_confirmations(
        self: Self, now: datetime
    ) -> list[PendingConfirmationRecord]: ...


# ---------- CostMeter ----------

# drain() returns everything recorded since the last drain and clears the buffer.
# The agent loop is single-threaded per session for CLI and scenarios, so no lock
# is needed there. This is NOT true for the web surface: turns are dispatched via
# asyncio.create_task with no per-session serialization, so a shared meter can see
# interleaved record()/drain() calls across concurrent turns. See docs/FOLLOWUPS.md
# ("Web surface permits intra-session turn interleaving into a shared meter").


@runtime_checkable
class CostMeter(Protocol):
    def record(self: Self, call: LLMCall) -> None: ...

    def drain(self: Self) -> list[LLMCall]: ...


# ---------- GeocoderPort ----------


@runtime_checkable
class GeocoderPort(Protocol):
    async def geocode(self: Self, query: str) -> AddressRef: ...


# ---------- ModelRuntime ----------

# One bound tool handler: the args the model sent in, the JSON-able result out.
ToolCallable = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@runtime_checkable
class ModelRuntime(Protocol):
    """Drives one user turn through a model until it returns its final text.

    `tools` are the catalog's Anthropic-shaped tool definitions and `handlers`
    the catalog's bound closures, keyed by tool name; a runtime exposes exactly
    those, and every tool call reaches the model's tool only through
    `handlers[name]` (so the gated tools keep their `ConfirmationChannel`,
    invariant 2). Each model call is recorded on `meter` as one `LLMCall`.
    Returns `(final_text, [*history, user_turn, *new_messages])` in Anthropic
    message shape.

    `history` is the caller's record of the conversation, which the caller
    persists and hands back next turn. A runtime may send it to the model
    (`AnthropicApiRuntime`) or may keep the conversation itself and only append
    to `history` (`ClaudeAgentSdkRuntime` resumes its own SDK session). So one
    instance serves exactly one conversation: build a fresh runtime per session
    and pass it back the history it returned, never a different one.

    Tool-exception contract (the same on every runtime). When a handler raises:
      (a) `run_turn` raises that same exception object;
      (b) no other handler runs in that turn;
      (c) the model is not called again in that turn, so no tool result for the
          failed call reaches it;
      (d) no history is returned, so the caller keeps its previous history;
      (e) model calls made before the failure stay recorded on `meter`.

    `close()` ends the session: it releases session-scoped state the runtime
    keeps (the SDK runtime deletes the Claude Code transcripts its turns
    wrote). Synchronous, idempotent, and it never raises. Every surface calls
    it at session end (REPL exit, scenario end, web eviction and shutdown).
    """

    def close(self: Self) -> None: ...

    async def run_turn(
        self: Self,
        *,
        user_message: str,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
        clock: Clock,
    ) -> tuple[str, list[dict[str, Any]]]: ...
