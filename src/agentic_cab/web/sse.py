"""SessionEventBus — per-subscriber fan-out of action-log rows and
pending-confirmation prompts to the browser via SSE.

Design:
- Every subscriber (one per open `EventSource`) gets its own bounded queue, and
  `publish` fans a row out to all subscribers of the session, so two tabs (or an
  overlapping reconnect) each receive every event.
- A session entry exists only while it has at least one subscriber. `publish`
  never creates one: with nobody listening the row is dropped, so publishes to
  unknown or evicted session ids cannot grow memory. The last `close` (or
  `close_session`, called on session eviction) removes the entry.
- Bound: at most `_QUEUE_MAX` rows per subscriber. A subscriber that falls that
  far behind is disconnected (queue drained, iteration ended) rather than silently
  losing rows; the browser's EventSource reconnects and pending prompts are
  replayed by the stream (see web/app.py `_event_stream`).
- The JSONL action log (logs/<session_id>.jsonl) is the durable store; the bus is
  only for real-time delivery.
- Concurrency: everything runs on one event loop and `open`/`close`/
  `close_session`/`publish` never await, so check-then-act cannot interleave.
- Layer: web/* only. Nothing in tools/ or adapters/ may import from here.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Any, Self

import structlog

_log = structlog.get_logger(__name__)

_QUEUE_MAX = 256


class _Closed:
    """End-of-stream marker; never visible outside this module."""


_CLOSED = _Closed()


class Subscription:
    """One subscriber's bounded queue. A context manager and an async iterator.

    Leaving the `with` block closes it; iteration ends once the bus closes it
    (by `close`, `close_session`, or an overflow disconnect).
    """

    def __init__(self: Self, bus: SessionEventBus, session_id: str) -> None:
        self._bus = bus
        self.session_id = session_id
        # Unbounded at the asyncio level so the end marker always fits; the row
        # bound is enforced in `offer`.
        self._queue: asyncio.Queue[dict[str, Any] | _Closed] = asyncio.Queue()
        self._ended = False

    def __enter__(self: Self) -> Self:
        return self

    def __exit__(
        self: Self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._bus.close(self)

    def __aiter__(self: Self) -> Self:
        return self

    async def __anext__(self: Self) -> dict[str, Any]:
        if self._ended:
            raise StopAsyncIteration
        item = await self._queue.get()
        if isinstance(item, _Closed):
            self._ended = True
            raise StopAsyncIteration
        return item

    def offer(self: Self, row: dict[str, Any]) -> bool:
        """Enqueue *row*; False (nothing enqueued) if the subscriber is full."""
        if self._queue.qsize() >= _QUEUE_MAX:
            return False
        self._queue.put_nowait(row)
        return True

    def discard_buffered(self: Self) -> None:
        """Drop every buffered row (used before an overflow disconnect)."""
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def end(self: Self) -> None:
        """Let the reader finish what is buffered, then stop iterating."""
        self._queue.put_nowait(_CLOSED)


class SessionEventBus:
    """Fan-out event bus: a list of subscriptions per session_id."""

    def __init__(self: Self) -> None:
        self._subs: dict[str, list[Subscription]] = {}

    def open(self: Self, session_id: str) -> Subscription:
        """Register and return a new subscription (synchronously, so nothing is missed)."""
        sub = Subscription(self, session_id)
        self._subs.setdefault(session_id, []).append(sub)
        return sub

    def close(self: Self, sub: Subscription) -> None:
        """Unregister *sub*; drop the session entry once empty. Idempotent."""
        subs = self._subs.get(sub.session_id)
        if subs is None or sub not in subs:
            return
        subs.remove(sub)
        if not subs:
            del self._subs[sub.session_id]
        sub.end()

    def close_session(self: Self, session_id: str) -> None:
        """Close every subscription on *session_id* and drop its entry."""
        for sub in self._subs.pop(session_id, []):
            sub.end()

    def session_count(self: Self) -> int:
        return len(self._subs)

    def subscriber_count(self: Self, session_id: str) -> int:
        return len(self._subs.get(session_id, ()))

    def publish(self: Self, session_id: str, row: dict[str, Any]) -> None:
        """Deliver *row* to every current subscriber of the session; never blocks.

        No subscribers: the row is dropped and no entry is created. A subscriber
        whose queue is full is disconnected.
        """
        # Snapshot: an overflow disconnect mutates the list mid-loop.
        for sub in tuple(self._subs.get(session_id, ())):
            if not sub.offer(row):
                sub.discard_buffered()
                self.close(sub)
                _log.warning("web.sse.subscriber_dropped", session_id=session_id)

    async def subscribe(self: Self, session_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """Yield rows published after this call until the subscription is closed.

        Thin wrapper over `open`; closing the generator unregisters the subscriber.
        """
        with self.open(session_id) as sub:
            async for row in sub:
                yield row
