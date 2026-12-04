"""Shared machinery for the gated tools (confirm_booking, cancel_booking)."""

from __future__ import annotations

from types import TracebackType
from typing import Any, Self

import structlog

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, Clock, CostMeter
from agentic_cab.core.pricing import cost_fields

_log = structlog.get_logger(__name__)


class ActionRecorder:
    """Writes one gated action's log rows, all under one ``action_id`` (invariant 6).

    Entering the ``with`` block logs ``requested``. Leaving it without an ``outcome``
    logs an error one, so a requested action is always closed, also on an exception or a
    task cancellation. That row names the exception type only, never its text (invariant 8).
    """

    def __init__(
        self: Self,
        *,
        tool: str,
        args: dict[str, Any],
        log: ActionLog,
        clock: Clock,
        meter: CostMeter,
        session_id: str,
        turn_id: str,
    ) -> None:
        self._action_id = new_action_id()
        self._tool = tool
        self._args = args
        self._log = log
        self._clock = clock
        self._meter = meter
        self._session_id = session_id
        self._turn_id = turn_id
        self._outcome_attempted = False

    def __enter__(self: Self) -> Self:
        self._emit("requested", {"turn_id": self._turn_id, "args": self._args, "actor": "agent"})
        return self

    def __exit__(
        self: Self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._outcome_attempted:
            self.fail(exc_type.__name__ if exc_type is not None else "missing outcome")

    def verified(
        self: Self, checks: dict[str, Any], result: str, reason: str | None = None
    ) -> None:
        row: dict[str, Any] = {"checks": checks, "result": result}
        if reason is not None:
            row["reason"] = reason
        self._emit("verified", row)

    def executed(
        self: Self,
        *,
        provider: str,
        method: str,
        idempotency_key: str,
        latency_ms: int,
        replayed: bool,
    ) -> None:
        self._emit(
            "executed",
            {
                "provider": provider,
                "method": method,
                "idempotency_key": idempotency_key,
                "request": self._args,
                "latency_ms": latency_ms,
                "replayed": replayed,
            },
        )

    def outcome(
        self: Self,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Close the action, draining the cost meter. Returns the tool's result."""
        self._outcome_attempted = True
        self._emit(
            "outcome",
            {
                "status": status,
                "result": result,
                "error": error,
                **cost_fields(self._meter.drain()),
            },
        )
        return {"status": status, "action_id": self._action_id, **(result or {})}

    def fail(self: Self, error: str) -> None:
        """Close the action as failed. Never raises, so the caller's exception survives."""
        try:
            self.outcome("error", error=error)
        except Exception:
            _log.exception("gated.outcome_emit_failed", action_id=self._action_id)

    def _emit(self: Self, kind: str, fields: dict[str, Any]) -> None:
        self._log.emit(
            {
                "ts": self._clock.now().isoformat(),
                "session_id": self._session_id,
                "action_id": self._action_id,
                "kind": kind,
                "tool": self._tool,
                **fields,
            }
        )


__all__ = ["ActionRecorder"]
