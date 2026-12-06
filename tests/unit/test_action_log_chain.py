"""JSONLActionLog stamps a hash chain over redacted rows (CLAUDE.md inv. 6, 7, 8)."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.core.audit_chain import (
    PREV_HASH_KEY,
    ROW_HASH_KEY,
    SEAL_KIND,
    compute_row_hash,
    genesis_hash,
    verify_chain,
)

_SID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"


def _lines(base: Path, sid: str = _SID) -> list[str]:
    return (base / f"{sid}.jsonl").read_text(encoding="utf-8").splitlines()


def _seal(log: JSONLActionLog, sid: str = _SID) -> None:
    rows = log.read(sid)
    log.emit(
        {
            "session_id": sid,
            "kind": SEAL_KIND,
            "row_count": len(rows),
            "final_hash": rows[-1][ROW_HASH_KEY],
        }
    )


def test_every_persisted_line_is_chained(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    for i in range(3):
        log.emit({"session_id": _SID, "kind": "requested", "action_id": f"A{i}"})
    lines = _lines(tmp_path)
    first = json.loads(lines[0])
    assert first[PREV_HASH_KEY] == genesis_hash(_SID)  # noqa: S101 pytest assertion
    for line in lines:
        row = json.loads(line)
        assert row[ROW_HASH_KEY] == compute_row_hash(row)  # noqa: S101 pytest assertion
    assert verify_chain(_SID, lines).status == "unsealed"  # noqa: S101 pytest assertion
    _seal(log)
    assert verify_chain(_SID, _lines(tmp_path)).status == "ok"  # noqa: S101 pytest assertion


def test_hash_covers_redacted_form(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit(
        {
            "session_id": _SID,
            "kind": "requested",
            "args": {"pickup_address": "742 Evergreen Terrace", "note": "call 555-123-4567"},
        }
    )
    (line,) = _lines(tmp_path)
    assert "Evergreen" not in line  # noqa: S101 pytest assertion
    assert "555-123-4567" not in line  # noqa: S101 pytest assertion
    row = json.loads(line)
    assert row["args"]["pickup_address"] == "[redacted-address]"  # noqa: S101 pytest assertion
    assert row["args"]["note"] == "call [redacted-phone]"  # noqa: S101 pytest assertion
    assert row[ROW_HASH_KEY] == compute_row_hash(row)  # noqa: S101 pytest assertion


def test_hash_covers_normalised_shape(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit({"session_id": _SID, "kind": "requested", "path": tmp_path.name, "t": (1, 2)})
    (line,) = _lines(tmp_path)
    row = json.loads(line)
    assert row["t"] == [1, 2]  # noqa: S101 pytest assertion
    assert row[ROW_HASH_KEY] == compute_row_hash(row)  # noqa: S101 pytest assertion


def test_caller_supplied_chain_keys_are_overwritten(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit({"session_id": _SID, "kind": "requested", PREV_HASH_KEY: "x", ROW_HASH_KEY: "y"})
    (line,) = _lines(tmp_path)
    row = json.loads(line)
    assert row[PREV_HASH_KEY] == genesis_hash(_SID)  # noqa: S101 pytest assertion
    assert row[ROW_HASH_KEY] == compute_row_hash(row)  # noqa: S101 pytest assertion


def test_two_instances_share_one_chain(tmp_path: Path) -> None:
    a, b = JSONLActionLog(log_dir=tmp_path), JSONLActionLog(log_dir=tmp_path)
    for i in range(6):
        (a if i % 2 else b).emit({"session_id": _SID, "kind": "requested", "n": i})
    _seal(a)
    assert verify_chain(_SID, _lines(tmp_path)).status == "ok"  # noqa: S101 pytest assertion


def test_concurrent_emits_keep_one_chain(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)

    def worker(t: int) -> None:
        for i in range(50):
            log.emit({"session_id": _SID, "kind": "requested", "t": t, "i": i})

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    _seal(log)
    report = verify_chain(_SID, _lines(tmp_path))
    assert report.status == "ok", report  # noqa: S101 pytest assertion
    assert report.rows == 401  # noqa: S101 pytest assertion


def test_emit_after_seal_appends_logs_and_breaks_verify(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit({"session_id": _SID, "kind": "requested"})
    _seal(log)
    seal_hash = log.read(_SID)[-1][ROW_HASH_KEY]
    with capture_logs() as logs:
        log.emit({"session_id": _SID, "kind": "executed", "action_id": "A1"})
    rows = log.read(_SID)
    assert len(rows) == 3  # noqa: S101 pytest assertion
    late = rows[-1]
    assert late["kind"] == "executed"  # noqa: S101 pytest assertion
    assert late[PREV_HASH_KEY] == seal_hash  # noqa: S101 pytest assertion
    assert late[ROW_HASH_KEY] == compute_row_hash(late)  # noqa: S101 pytest assertion
    warnings = [e for e in logs if e["event"] == "action_log.emit_after_seal"]
    assert len(warnings) == 1  # noqa: S101 pytest assertion
    assert warnings[0]["log_level"] == "warning"  # noqa: S101 pytest assertion
    assert warnings[0]["session_id"] == _SID  # noqa: S101 pytest assertion
    assert warnings[0]["kind"] == "executed"  # noqa: S101 pytest assertion
    report = verify_chain(_SID, _lines(tmp_path))
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 3  # noqa: S101 pytest assertion
    assert report.reason == "row after seal"  # noqa: S101 pytest assertion


def test_emit_before_seal_logs_nothing(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    with capture_logs() as logs:
        log.emit({"session_id": _SID, "kind": "requested"})
        log.emit({"session_id": _SID, "kind": "requested"})
    assert logs == []  # noqa: S101 pytest assertion


def test_emit_does_not_mutate_input(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    row: dict[str, Any] = {
        "session_id": _SID,
        "kind": "requested",
        "args": {"pickup_address": "742 Evergreen Terrace"},
    }
    before = copy.deepcopy(row)
    log.emit(row)
    assert row == before  # noqa: S101 pytest assertion


def test_tail_read_spans_chunks(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit({"session_id": _SID, "kind": "requested", "blob": "x" * 20000})
    log.emit({"session_id": _SID, "kind": "requested", "blob": "y" * 20000})
    _seal(log)
    assert verify_chain(_SID, _lines(tmp_path)).status == "ok"  # noqa: S101 pytest assertion


def test_read_returns_chain_fields(tmp_path: Path) -> None:
    log = JSONLActionLog(log_dir=tmp_path)
    log.emit({"session_id": _SID, "kind": "requested"})
    (row,) = log.read(_SID)
    assert set(row) == {"session_id", "kind", PREV_HASH_KEY, ROW_HASH_KEY}  # noqa: S101 pytest assertion
