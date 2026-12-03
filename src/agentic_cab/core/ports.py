"""All port Protocols. Adapters depend on this; the agent never imports an adapter directly.

See spec §3 (layers), §5 (BookingProvider), §6 (ConfirmationChannel), §10 (GeocoderPort),
§10a (StateStore). `ModelRuntime` is the model "brain" the agent drives.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel

from agentic_cab.core.types import (
    AddressRef,
    Booking,
    BookingEvent,
    Draft,
    Intent,
    LLMCall,
    Money,
    Option,
)

# ---------- BookingProvider ----------


@runtime_checkable
class BookingProvider(Protocol):
    name: str
    supported_intent_kinds: ClassVar[set[str]]

    async def discover(self: Self, intent: Intent) -> list[Option]: ...

    async def prepare(self: Self, option_id: str) -> Draft: ...

    async def confirm(self: Self, draft_id: str, idempotency_key: str) -> Booking: ...

    async def track(self: Self, booking_id: str) -> Booking: ...

    async def cancel(self: Self, booking_id: str, idempotency_key: str) -> Booking: ...

    async def quote_cancel_fee(self: Self, booking_id: str) -> Money: ...


# ---------- ConfirmationChannel ----------


class ConfirmationRequest(BaseModel):
    subject_id: str
    subject_kind: Literal["draft", "booking"]
    summary: str
    fingerprint: str
    details: dict[str, Any]
    expires_at: datetime


ConfirmationChannelKind = Literal["cli", "web", "scripted"]


class ConfirmationResult(BaseModel):
    """Outcome of a gate decision, logged verbatim on the `verified` row.

    `approver_id` is a server-issued principal identifier (never client-supplied);
    it is None unless approved. `channel` names the gate surface that decided.
    Both default to None so ad-hoc test channels stay valid; every real channel
    fills `channel` and, on approval, `approver_id`.
    """

    approved: bool
    reason: Literal["approved", "declined", "expired", "timeout"]
    approved_at: datetime | None
    approver: str | None
    approver_id: str | None = None
    channel: ConfirmationChannelKind | None = None


@dataclass
class PendingConfirmationRecord:
    """Row returned by list_pending_confirmations — includes the original session_id."""

    session_id: str
    request: ConfirmationRequest


@runtime_checkable
class ConfirmationChannel(Protocol):
    async def request(self: Self, req: ConfirmationRequest) -> ConfirmationResult: ...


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
        self: Self, booking_id: str, status: str, event: BookingEvent
    ) -> None: ...

    def list_active_bookings(self: Self) -> list[Booking]: ...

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

# One catalog tool handler: JSON-able args in, JSON-able result out. Structurally
# identical to `tools/catalog.py::ToolHandler`, declared here so the port depends
# on core alone (invariant 1).
ToolCallable = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@runtime_checkable
class ModelRuntime(Protocol):
    """The model "brain": runs one user turn, calling catalog tools until it replies.

    `tools` are Anthropic-shaped tool definitions and `handlers` the catalog's
    handler closures keyed by tool name; a runtime calls a tool only through
    `handlers`, so the gated tools keep their `ConfirmationChannel` (invariant 2).
    Every model call is recorded on `meter`. Returns the final assistant text and
    the Anthropic-shaped history `[*history, user, ...new]`.

    One runtime instance owns one conversation: pass back the history the
    previous turn returned, and use a new instance for a new conversation.
    `history` is the caller's record of that conversation. A stateless runtime
    sends it to the model; a runtime that keeps session state server-side
    (Claude Code's resumed session) treats it as advisory and may only warn when
    it diverges from what that runtime last returned.
    """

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
