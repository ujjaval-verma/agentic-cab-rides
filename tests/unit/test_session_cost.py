"""`emit_session_cost`: the session-close drain of the CostMeter.

The row it writes is a session-level row, outside the four-row gated contract
(CLAUDE.md invariant 6): its own fresh ULID action_id, no requested/verified/executed
row ever shares it. Money is integer microcents (invariant 10).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.core.audit_chain import PREV_HASH_KEY, ROW_HASH_KEY
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.ids import SESSION_ID_PATTERN
from agentic_cab.core.pricing import cost_fields
from agentic_cab.core.types import LLMCall
from tests.unit._cost_helpers import SessionCostFailingLog

_START = datetime(2026, 5, 19, 12, 0, tzinfo=UTC)
_SESSION_ID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"


def _call(input_tokens: int, output_tokens: int, cost: int) -> LLMCall:
    return LLMCall(
        provider="anthropic",
        model=MODEL_ID,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_microcents=cost,
        latency_ms=1234,
        cost_basis="billed",
    )


def test_cost_fields_strips_latency_and_totals_the_calls() -> None:
    fields = cost_fields([_call(100, 10, 75_000), _call(200, 20, 150_000)])

    assert fields["cost_microcents_since_last_action"] == 225_000  # noqa: S101 pytest assertion
    calls = fields["llm_calls_since_last_action"]
    assert [c["input_tokens"] for c in calls] == [100, 200]  # noqa: S101 pytest assertion
    assert all("latency_ms" not in c for c in calls)  # noqa: S101 pytest assertion


def test_cost_fields_of_no_calls_is_empty_and_zero() -> None:
    assert cost_fields([]) == {  # noqa: S101 pytest assertion
        "llm_calls_since_last_action": [],
        "cost_microcents_since_last_action": 0,
    }


def test_emits_one_session_cost_row_and_empties_the_meter(tmp_path: Path) -> None:
    meter = InMemoryCostMeter()
    meter.record(_call(100, 10, 75_000))
    meter.record(_call(200, 20, 150_000))
    log = JSONLActionLog(log_dir=tmp_path)

    row = emit_session_cost(
        meter=meter,
        log=log,
        clock=FrozenClock(start=_START),
        session_id=_SESSION_ID,
        reason="repl_exit",
    )

    rows = log.read(_SESSION_ID)
    assert len(rows) == 1  # noqa: S101 pytest assertion
    logged = rows[0]
    unchained = {k: v for k, v in logged.items() if k not in (PREV_HASH_KEY, ROW_HASH_KEY)}
    assert unchained == row  # noqa: S101 pytest assertion
    assert logged["kind"] == "session_cost"  # noqa: S101 pytest assertion
    assert logged["reason"] == "repl_exit"  # noqa: S101 pytest assertion
    assert logged["session_id"] == _SESSION_ID  # noqa: S101 pytest assertion
    assert logged["ts"] == _START.isoformat()  # noqa: S101 pytest assertion
    assert re.match(SESSION_ID_PATTERN, logged["action_id"])  # noqa: S101 pytest assertion
    assert logged["cost_microcents_since_last_action"] == 225_000  # noqa: S101 pytest assertion
    calls = logged["llm_calls_since_last_action"]
    assert [(c["input_tokens"], c["output_tokens"]) for c in calls] == [(100, 10), (200, 20)]  # noqa: S101 pytest assertion
    assert all("latency_ms" not in c for c in calls)  # noqa: S101 pytest assertion
    assert meter.drain() == []  # noqa: S101 pytest assertion


def test_empty_meter_emits_nothing(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)

    row = emit_session_cost(
        meter=InMemoryCostMeter(),
        log=log,
        clock=FrozenClock(start=_START),
        session_id=_SESSION_ID,
        reason="scenario_end",
    )

    assert row is None  # noqa: S101 pytest assertion
    assert log.read(_SESSION_ID) == []  # noqa: S101 pytest assertion


def test_failing_emit_is_logged_via_structlog_and_never_raised(tmp_path: Path) -> None:
    """Session close is cleanup: a broken log must not mask the caller's own error.

    The drained calls' total still reaches structlog, so the lost row is visible.
    """
    meter = InMemoryCostMeter()
    meter.record(_call(100, 10, 75_000))
    meter.record(_call(200, 20, 150_000))

    with capture_logs() as logs:
        row = emit_session_cost(
            meter=meter,
            log=SessionCostFailingLog(log_dir=tmp_path),
            clock=FrozenClock(start=_START),
            session_id=_SESSION_ID,
            reason="web_evicted",
        )

    assert row is None  # noqa: S101 pytest assertion
    failures = [e for e in logs if e["event"] == "session_cost.emit_failed"]
    assert len(failures) == 1  # noqa: S101 pytest assertion
    failure = failures[0]
    assert failure["log_level"] == "error"  # noqa: S101 pytest assertion
    assert failure["exc_info"] is True  # noqa: S101 pytest assertion
    assert failure["session_id"] == _SESSION_ID  # noqa: S101 pytest assertion
    assert failure["reason"] == "web_evicted"  # noqa: S101 pytest assertion
    assert failure["cost_microcents"] == 225_000  # noqa: S101 pytest assertion
    assert failure["llm_calls"] == 2  # noqa: S101 pytest assertion
