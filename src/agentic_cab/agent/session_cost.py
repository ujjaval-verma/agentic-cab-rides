"""Session-close drain of the CostMeter into one `session_cost` action-log row.

Gated `outcome` rows drain the meter at each confirm/cancel, so every model call made
after the last gated action — the final reply, any read-only turns — would otherwise be
lost when the session ends. The three session-end points (REPL exit, scenario end, web
session eviction) call `emit_session_cost` to record that tail.

The row is session-level, outside the four-row gated contract (CLAUDE.md invariant 6):
it carries its own fresh ULID `action_id`, which no requested/verified/executed/outcome
row ever shares. Its cost fields have the same names as the gated outcome rows', so
summing `cost_microcents_since_last_action` over all rows gives the session total.

Layer: agent. Takes ports only (CostMeter, ActionLog, Clock); callers sit above it.
"""

from __future__ import annotations

from typing import Any, Literal

from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, Clock, CostMeter
from agentic_cab.core.pricing import cost_fields

SessionCostReason = Literal["repl_exit", "scenario_end", "web_evicted"]


def emit_session_cost(
    *,
    meter: CostMeter,
    log: ActionLog,
    clock: Clock,
    session_id: str,
    reason: SessionCostReason,
) -> dict[str, Any] | None:
    """Drain `meter` into one `session_cost` row; emit nothing if it is empty.

    Returns the emitted row, or None when there was nothing to record.
    """
    calls = meter.drain()
    if not calls:
        return None
    row: dict[str, Any] = {
        "ts": clock.now().isoformat(),
        "session_id": session_id,
        "action_id": new_action_id(),
        "kind": "session_cost",
        "reason": reason,
        **cost_fields(calls),
    }
    log.emit(row)
    return row


__all__ = ["SessionCostReason", "emit_session_cost"]
