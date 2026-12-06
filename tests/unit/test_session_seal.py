"""`emit_session_seal`: the session-end row that records the chain's final hash."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.agent.session_seal import emit_session_seal
from agentic_cab.core.audit_chain import ROW_HASH_KEY, SEAL_KIND, verify_chain
from agentic_cab.core.ids import SESSION_ID_PATTERN

_START = datetime(2026, 5, 19, 12, 0, tzinfo=UTC)
_SID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"


class _FailingSealLog(JSONLActionLog):
    def emit(self, row: dict[str, Any]) -> None:
        if row.get("kind") == SEAL_KIND:
            raise OSError("disk full at seal")
        super().emit(row)


def _lines(base: Path) -> list[str]:
    return (base / f"{_SID}.jsonl").read_text(encoding="utf-8").splitlines()


def _seed(log: JSONLActionLog, n: int = 2) -> None:
    for i in range(n):
        log.emit({"session_id": _SID, "kind": "requested", "action_id": f"A{i}"})


def test_seals_non_empty_log(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    _seed(log)
    prior = log.read(_SID)[-1][ROW_HASH_KEY]

    row = emit_session_seal(
        log=log, clock=FrozenClock(start=_START), session_id=_SID, reason="repl_exit"
    )

    assert row is not None  # noqa: S101 pytest assertion
    rows = log.read(_SID)
    assert len(rows) == 3  # noqa: S101 pytest assertion
    seal = rows[-1]
    assert seal["kind"] == SEAL_KIND  # noqa: S101 pytest assertion
    assert seal["reason"] == "repl_exit"  # noqa: S101 pytest assertion
    assert seal["final_hash"] == prior  # noqa: S101 pytest assertion
    assert seal["row_count"] == 2  # noqa: S101 pytest assertion
    assert seal["ts"] == _START.isoformat()  # noqa: S101 pytest assertion
    assert re.match(SESSION_ID_PATTERN, seal["action_id"])  # noqa: S101 pytest assertion
    assert seal["action_id"] not in {"A0", "A1"}  # noqa: S101 pytest assertion
    report = verify_chain(_SID, _lines(tmp_path))
    assert report.status == "ok"  # noqa: S101 pytest assertion


def test_empty_session_writes_nothing(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    row = emit_session_seal(
        log=log, clock=FrozenClock(start=_START), session_id=_SID, reason="scenario_end"
    )
    assert row is None  # noqa: S101 pytest assertion
    assert not (tmp_path / f"{_SID}.jsonl").exists()  # noqa: S101 pytest assertion


def test_failing_emit_is_logged_not_raised(tmp_path: Path) -> None:
    log = _FailingSealLog(log_dir=tmp_path)
    _seed(log)
    with capture_logs() as logs:
        row = emit_session_seal(
            log=log, clock=FrozenClock(start=_START), session_id=_SID, reason="web_evicted"
        )
    assert row is None  # noqa: S101 pytest assertion
    failures = [e for e in logs if e["event"] == "session_seal.emit_failed"]
    assert len(failures) == 1  # noqa: S101 pytest assertion
    assert failures[0]["log_level"] == "error"  # noqa: S101 pytest assertion
    assert failures[0]["session_id"] == _SID  # noqa: S101 pytest assertion
    assert failures[0]["reason"] == "web_evicted"  # noqa: S101 pytest assertion
    assert verify_chain(_SID, _lines(tmp_path)).status == "unsealed"  # noqa: S101 pytest assertion


def test_second_seal_is_refused_and_logged(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    _seed(log)
    clock = FrozenClock(start=_START)
    emit_session_seal(log=log, clock=clock, session_id=_SID, reason="web_evicted")
    with capture_logs() as logs:
        row = emit_session_seal(log=log, clock=clock, session_id=_SID, reason="web_shutdown")
    assert row is None  # noqa: S101 pytest assertion
    assert [e["event"] for e in logs] == ["session_seal.already_sealed"]  # noqa: S101 pytest assertion
    assert logs[0]["log_level"] == "warning"  # noqa: S101 pytest assertion
    assert logs[0]["reason"] == "web_shutdown"  # noqa: S101 pytest assertion
    seals = [r for r in log.read(_SID) if r["kind"] == SEAL_KIND]
    assert len(seals) == 1  # noqa: S101 pytest assertion
    assert verify_chain(_SID, _lines(tmp_path)).status == "ok"  # noqa: S101 pytest assertion


def test_reseal_after_late_row_is_refused(tmp_path: Path) -> None:
    """A late row after the seal must not be papered over by a second seal."""
    log = JSONLActionLog(log_dir=tmp_path)
    _seed(log)
    clock = FrozenClock(start=_START)
    emit_session_seal(log=log, clock=clock, session_id=_SID, reason="web_evicted")
    log.emit({"session_id": _SID, "kind": "outcome", "action_id": "A0"})
    with capture_logs() as logs:
        row = emit_session_seal(log=log, clock=clock, session_id=_SID, reason="web_shutdown")
    assert row is None  # noqa: S101 pytest assertion
    assert [e["event"] for e in logs] == ["session_seal.already_sealed"]  # noqa: S101 pytest assertion
    seals = [r for r in log.read(_SID) if r["kind"] == SEAL_KIND]
    assert len(seals) == 1  # noqa: S101 pytest assertion
    report = verify_chain(_SID, _lines(tmp_path))
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.reason == "row after seal"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 4  # noqa: S101 pytest assertion
