"""Async polling helpers shared by the web unit tests (bus, channel, routes)."""

from __future__ import annotations

import asyncio

from agentic_cab.web.channel import WebConfirmationChannel
from agentic_cab.web.sse import SessionEventBus

_POLL_STEPS = 200
_POLL_INTERVAL_S = 0.01


async def await_subscribers(bus: SessionEventBus, session_id: str, count: int) -> None:
    """Wait (bounded) until *session_id* has exactly *count* bus subscribers."""
    for _ in range(_POLL_STEPS):
        if bus.subscriber_count(session_id) == count:
            return
        await asyncio.sleep(_POLL_INTERVAL_S)
    raise AssertionError(f"expected {count} subscriber(s) on {session_id}")


async def await_pending(channel: WebConfirmationChannel) -> None:
    """Wait (bounded) until *channel* holds a pending confirmation."""
    for _ in range(_POLL_STEPS):
        if channel.has_pending():
            return
        await asyncio.sleep(_POLL_INTERVAL_S)
    raise AssertionError("confirmation never became pending")
