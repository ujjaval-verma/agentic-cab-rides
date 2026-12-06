"""Pure hash-chain verifier over hand-built action-log lines."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from agentic_cab.core.audit_chain import (
    PREV_HASH_KEY,
    ROW_HASH_KEY,
    SEAL_KIND,
    canonical_row_bytes,
    compute_row_hash,
    genesis_hash,
    verify_chain,
)

_SID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"
_OTHER_SID = "01KS5HMK9QJZ8PCJ92B9VM7BRB"


def _chain(session_id: str, bodies: list[dict[str, Any]], *, seal: bool = True) -> list[str]:
    prev = genesis_hash(session_id)
    out: list[str] = []
    rows = [{"session_id": session_id, **b} for b in bodies]
    if seal:
        rows.append({"session_id": session_id, "kind": SEAL_KIND, "row_count": len(bodies)})
    for row in rows:
        if row.get("kind") == SEAL_KIND:
            row["final_hash"] = prev
        row[PREV_HASH_KEY] = prev
        row[ROW_HASH_KEY] = compute_row_hash(row)
        prev = row[ROW_HASH_KEY]
        out.append(json.dumps(row, separators=(",", ":")))
    return out


def _bodies(n: int = 4) -> list[dict[str, Any]]:
    return [{"kind": "requested", "action_id": f"A{i}", "n": i} for i in range(n)]


def test_genesis_binds_session() -> None:
    expected = hashlib.sha256(f"agentic-cab-action-log:v1:{_SID}".encode()).hexdigest()
    assert genesis_hash(_SID) == expected  # noqa: S101 pytest assertion
    assert genesis_hash(_SID) != genesis_hash(_OTHER_SID)  # noqa: S101 pytest assertion


def test_canonical_bytes_sorted_compact_and_not_nfc_folded() -> None:
    assert canonical_row_bytes({"b": 1, "a": "é"}) == '{"a":"é","b":1}'.encode()  # noqa: S101 pytest assertion
    nfc, nfd = "é", "é"
    assert compute_row_hash({"x": nfc}) != compute_row_hash({"x": nfd})  # noqa: S101 pytest assertion


def test_row_hash_excludes_itself() -> None:
    row: dict[str, Any] = {"a": 1}
    h = compute_row_hash(row)
    assert compute_row_hash({**row, ROW_HASH_KEY: "junk"}) == h  # noqa: S101 pytest assertion


def test_intact_sealed_chain_is_ok() -> None:
    lines = _chain(_SID, _bodies())
    report = verify_chain(_SID, lines)
    assert report.status == "ok"  # noqa: S101 pytest assertion
    assert report.rows == 5  # noqa: S101 pytest assertion
    assert report.first_broken_line is None  # noqa: S101 pytest assertion
    assert report.final_hash == json.loads(lines[-1])[ROW_HASH_KEY]  # noqa: S101 pytest assertion


def test_edited_row_breaks_at_that_row() -> None:
    lines = _chain(_SID, _bodies())
    row = json.loads(lines[1])
    row["n"] = 99
    lines[1] = json.dumps(row)
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 2  # noqa: S101 pytest assertion
    assert "row_hash" in report.reason  # noqa: S101 pytest assertion


def test_edited_row_with_recomputed_hash_breaks_at_next_row() -> None:
    lines = _chain(_SID, _bodies())
    row = json.loads(lines[1])
    row["n"] = 99
    row[ROW_HASH_KEY] = compute_row_hash(row)
    lines[1] = json.dumps(row)
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 3  # noqa: S101 pytest assertion
    assert "prev_hash" in report.reason  # noqa: S101 pytest assertion


def test_deleted_row_breaks_at_its_position() -> None:
    lines = _chain(_SID, _bodies())
    del lines[1]
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 2  # noqa: S101 pytest assertion


def test_deleted_last_row_breaks_at_seal() -> None:
    lines = _chain(_SID, _bodies())
    del lines[-2]
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == len(lines)  # noqa: S101 pytest assertion


def test_inserted_duplicate_breaks_at_insertion_point() -> None:
    lines = _chain(_SID, _bodies())
    lines.insert(2, lines[1])
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 3  # noqa: S101 pytest assertion


def test_swapped_rows_break_at_first_of_them() -> None:
    lines = _chain(_SID, _bodies())
    lines[1], lines[2] = lines[2], lines[1]
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 2  # noqa: S101 pytest assertion


def test_missing_seal_is_unsealed() -> None:
    lines = _chain(_SID, _bodies(), seal=False)
    report = verify_chain(_SID, lines)
    assert report.status == "unsealed"  # noqa: S101 pytest assertion
    assert report.rows == 4  # noqa: S101 pytest assertion
    assert report.first_broken_line is None  # noqa: S101 pytest assertion


def test_empty_file_is_unsealed() -> None:
    report = verify_chain(_SID, [])
    assert report.status == "unsealed"  # noqa: S101 pytest assertion
    assert report.rows == 0  # noqa: S101 pytest assertion


def test_row_after_seal_is_broken() -> None:
    lines = _chain(_SID, _bodies())
    seal = json.loads(lines[-1])
    extra: dict[str, Any] = {
        "session_id": _SID,
        "kind": "requested",
        PREV_HASH_KEY: seal[ROW_HASH_KEY],
    }
    extra[ROW_HASH_KEY] = compute_row_hash(extra)
    lines.append(json.dumps(extra))
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == len(lines)  # noqa: S101 pytest assertion
    assert "after seal" in report.reason  # noqa: S101 pytest assertion


def test_torn_last_line_is_broken() -> None:
    lines = _chain(_SID, _bodies(), seal=False)
    lines[-1] = lines[-1][:20]
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 4  # noqa: S101 pytest assertion


def test_blank_line_is_broken() -> None:
    lines = _chain(_SID, _bodies())
    lines.insert(1, "")
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 2  # noqa: S101 pytest assertion


def test_non_object_line_is_broken() -> None:
    report = verify_chain(_SID, ["[1,2]"])
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 1  # noqa: S101 pytest assertion


def test_foreign_session_file_breaks_at_row_1() -> None:
    lines = _chain(_OTHER_SID, _bodies())
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 1  # noqa: S101 pytest assertion


def test_copied_file_with_rewritten_session_id_breaks_at_row_1() -> None:
    lines = _chain(_OTHER_SID, _bodies())
    row = json.loads(lines[0])
    row["session_id"] = _SID
    row[ROW_HASH_KEY] = compute_row_hash(row)
    lines[0] = json.dumps(row)
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 1  # noqa: S101 pytest assertion
    assert "prev_hash" in report.reason  # noqa: S101 pytest assertion


def test_seal_with_wrong_final_hash_is_broken() -> None:
    lines = _chain(_SID, _bodies())
    seal = json.loads(lines[-1])
    seal["final_hash"] = "0" * 64
    seal[ROW_HASH_KEY] = compute_row_hash(seal)
    lines[-1] = json.dumps(seal)
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == len(lines)  # noqa: S101 pytest assertion
    assert "final_hash" in report.reason  # noqa: S101 pytest assertion


def test_seal_with_wrong_row_count_is_broken() -> None:
    lines = _chain(_SID, _bodies())
    seal = json.loads(lines[-1])
    seal["row_count"] = 3
    seal[ROW_HASH_KEY] = compute_row_hash(seal)
    lines[-1] = json.dumps(seal)
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == len(lines)  # noqa: S101 pytest assertion
    assert "row_count" in report.reason  # noqa: S101 pytest assertion


def test_pre_chain_log_breaks_at_row_1() -> None:
    lines = [json.dumps({"session_id": _SID, "kind": "requested"})]
    report = verify_chain(_SID, lines)
    assert report.status == "broken"  # noqa: S101 pytest assertion
    assert report.first_broken_line == 1  # noqa: S101 pytest assertion
