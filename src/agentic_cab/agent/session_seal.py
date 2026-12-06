"""Session-end `session_seal` row: records the action-log chain's final hash.

Each session-end point (REPL exit, scenario end, web eviction, web shutdown) calls
`emit_session_seal` right after `emit_session_cost`, so the seal is the file's last
row. The verifier (`make audit-verify`) then reports `ok` for a sealed chain and
`unsealed` for a file that ends without one (a crash, or a trailing deletion).

The row is session-level, outside the four-row gated contract (CLAUDE.md invariant 6),
like `session_cost`: it carries its own fresh ULID `action_id`, and no cost fields.

Failure policy: never raises, for the same reason as `emit_session_cost` — callers run
it as cleanup. Failures go to structlog as `session_seal.emit_failed`. A session is
sealed at most once: if any row is already a seal (including one followed by late
rows), it writes nothing and logs `session_seal.already_sealed`, so a second seal
can never hide a late row from the verifier. A row emitted between `read` and `emit`
makes the seal's `row_count`/`final_hash` disagree with its position, which the
verifier reports as broken.

Layer: agent. Takes ports only (ActionLog, Clock); callers sit above it.
"""

from __future__ import annotations

from typing import Any, Literal

import structlog

from agentic_cab.core.audit_chain import ROW_HASH_KEY, SEAL_KIND
from agentic_cab.core.ids import new_action_id
from agentic_cab.core.ports import ActionLog, Clock

SessionSealReason = Literal["repl_exit", "scenario_end", "web_evicted", "web_shutdown"]

_log = structlog.get_logger(__name__)


def emit_session_seal(
    *,
    log: ActionLog,
    clock: Clock,
    session_id: str,
    reason: SessionSealReason,
) -> dict[str, Any] | None:
    """Append one `session_seal` row; emit nothing for a session with no rows.

    Returns the emitted row, or None when nothing was written: an empty session, a
    session that already has a seal (logged as `session_seal.already_sealed`), or a
    failure (logged via structlog, never raised).
    """
    try:
        rows = log.read(session_id)
        if not rows:
            return None
        if any(r.get("kind") == SEAL_KIND for r in rows):
            _log.warning("session_seal.already_sealed", session_id=session_id, reason=reason)
            return None
        row: dict[str, Any] = {
            "ts": clock.now().isoformat(),
            "session_id": session_id,
            "action_id": new_action_id(),
            "kind": SEAL_KIND,
            "reason": reason,
            "row_count": len(rows),
            "final_hash": rows[-1].get(ROW_HASH_KEY),
        }
        log.emit(row)
    except Exception:
        _log.exception("session_seal.emit_failed", session_id=session_id, reason=reason)
        return None
    return row


__all__ = ["SessionSealReason", "emit_session_seal"]
