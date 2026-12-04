"""Unit tests for tools/gated.py: the action recorder (CLAUDE.md inv. 6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.core.ports import ActionLog, CostMeter
from agentic_cab.tools.gated import ActionRecorder


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))


@pytest.fixture
def log(tmp_path: Path) -> JSONLActionLog:
    return JSONLActionLog(log_dir=tmp_path / "logs")


def _recorder(log: ActionLog, clock: FrozenClock, meter: CostMeter) -> ActionRecorder:
    return ActionRecorder(
        tool="confirm_booking",
        args={"draft_id": "D"},
        log=log,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )


@pytest.mark.parametrize("error", [RuntimeError("12 Elm St"), asyncio.CancelledError()])
def test_recorder_closes_the_action_when_the_block_raises(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter, error: BaseException
) -> None:
    with pytest.raises(type(error)), _recorder(log, clock, meter):
        raise error

    rows = log.read("S")
    assert [r["kind"] for r in rows] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert len({r["action_id"] for r in rows}) == 1  # noqa: S101 pytest assertion
    assert rows[1]["status"] == "error"  # noqa: S101 pytest assertion
    assert rows[1]["error"] == type(error).__name__  # noqa: S101 pytest assertion


def test_recorder_does_not_log_a_second_outcome(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter
) -> None:
    def reject_then_raise() -> None:
        with _recorder(log, clock, meter) as recorder:
            recorder.outcome("rejected", {"reason": "user declined"})
            raise RuntimeError("late")

    with pytest.raises(RuntimeError, match="late"):
        reject_then_raise()

    assert [r["kind"] for r in log.read("S")] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert log.read("S")[1]["status"] == "rejected"  # noqa: S101 pytest assertion


def test_recorder_closes_the_action_when_the_block_forgets_its_outcome(
    log: JSONLActionLog, clock: FrozenClock, meter: CostMeter
) -> None:
    with _recorder(log, clock, meter):
        pass

    assert [r["kind"] for r in log.read("S")] == ["requested", "outcome"]  # noqa: S101 pytest assertion
    assert log.read("S")[1]["status"] == "error"  # noqa: S101 pytest assertion


def test_failed_error_outcome_does_not_replace_the_original_exception(
    tmp_path: Path, clock: FrozenClock, meter: CostMeter
) -> None:
    class LogFailingOnOutcome(JSONLActionLog):
        def emit(self, row: dict[str, Any]) -> None:
            if row["kind"] == "outcome":
                raise OSError("disk full")
            super().emit(row)

    with (
        capture_logs() as captured,
        pytest.raises(RuntimeError, match="original"),
        _recorder(LogFailingOnOutcome(log_dir=tmp_path), clock, meter),
    ):
        raise RuntimeError("original")

    assert [e["event"] for e in captured] == ["gated.outcome_emit_failed"]  # noqa: S101 pytest assertion
