"""Hash chain over one session's action-log rows, and its offline verifier.

Each persisted row carries `prev_hash` (the previous row's `row_hash`, or the session's
genesis hash for row 1) and `row_hash` = sha256 over the row's canonical JSON with
`row_hash` itself removed. A session ends with one `session_seal` row whose
`final_hash` repeats the last pre-seal `row_hash` and whose `row_count` is the number
of rows before it.

The canonical form here is deliberately *not* `fingerprint.canonical_json`: that one
NFC-folds strings so equivalent addresses hash alike, which would let a code-point edit
pass audit. Audit wants byte-for-byte strictness.

Tamper-evident, not tamper-proof: anyone who can write the file can recompute the
whole chain and seal. See docs/ARCHITECTURE.md "Tamper evidence".

Layer: core. Pure, stdlib only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal, cast

ROW_HASH_KEY = "row_hash"
PREV_HASH_KEY = "prev_hash"
SEAL_KIND = "session_seal"
_GENESIS_PREFIX = "agentic-cab-action-log:v1:"

ChainStatus = Literal["ok", "broken", "unsealed"]


@dataclass(frozen=True)
class ChainReport:
    """Verifier verdict.

    `rows` counts the lines that verified. `first_broken_line` is 1-based and set only
    when `status == "broken"`. `final_hash` is the `row_hash` of the last verified
    row (the seal's, for an `ok` chain), or None when no row verified.
    """

    status: ChainStatus
    rows: int
    first_broken_line: int | None
    reason: str
    final_hash: str | None


def genesis_hash(session_id: str) -> str:
    """The `prev_hash` of row 1; binds the chain to its session id."""
    return hashlib.sha256(f"{_GENESIS_PREFIX}{session_id}".encode()).hexdigest()


def canonical_row_bytes(row: dict[str, Any]) -> bytes:
    """Sorted keys, no whitespace, no ASCII escaping, no Unicode normalisation."""
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def compute_row_hash(row: dict[str, Any]) -> str:
    """sha256 over the canonical bytes of `row` without its `row_hash` key."""
    body = {k: v for k, v in row.items() if k != ROW_HASH_KEY}
    return hashlib.sha256(canonical_row_bytes(body)).hexdigest()


def _broken(rows: int, line: int, reason: str, head: str | None) -> ChainReport:
    return ChainReport(
        status="broken", rows=rows, first_broken_line=line, reason=reason, final_hash=head
    )


def _parse(line: str) -> dict[str, Any] | None:
    try:
        parsed: object = json.loads(line)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return cast(dict[str, Any], parsed)


def _row_problem(
    session_id: str, row: dict[str, Any], expected_prev: str, line_no: int
) -> str | None:
    if row.get("session_id") != session_id:
        return f"session_id {row.get('session_id')!r} does not match {session_id!r}"
    if row.get(PREV_HASH_KEY) != expected_prev:
        return "prev_hash does not match the previous row (row deleted, inserted or reordered)"
    if row.get(ROW_HASH_KEY) != compute_row_hash(row):
        return "row_hash does not match the row's content (row edited)"
    if row.get("kind") == SEAL_KIND:
        if row.get("final_hash") != row.get(PREV_HASH_KEY):
            return "seal final_hash does not match the previous row_hash"
        if row.get("row_count") != line_no - 1:
            return f"seal row_count {row.get('row_count')!r} does not match {line_no - 1} rows"
    return None


def verify_chain(session_id: str, lines: list[str]) -> ChainReport:
    """Walk `lines` (one JSON row each, file order) and report the first break."""
    expected_prev = genesis_hash(session_id)
    head: str | None = None
    sealed = False
    for idx, line in enumerate(lines):
        line_no = idx + 1
        verified = idx
        if sealed:
            return _broken(verified, line_no, "row after seal", head)
        if not line.strip():
            return _broken(verified, line_no, "blank line", head)
        row = _parse(line)
        if row is None:
            return _broken(verified, line_no, "line is not a JSON object", head)
        problem = _row_problem(session_id, row, expected_prev, line_no)
        if problem is not None:
            return _broken(verified, line_no, problem, head)
        head = cast(str, row[ROW_HASH_KEY])
        expected_prev = head
        sealed = row.get("kind") == SEAL_KIND
    if not sealed:
        return ChainReport(
            status="unsealed",
            rows=len(lines),
            first_broken_line=None,
            reason="no session_seal row at end of file",
            final_hash=head,
        )
    return ChainReport(
        status="ok", rows=len(lines), first_broken_line=None, reason="", final_hash=head
    )


__all__ = [
    "PREV_HASH_KEY",
    "ROW_HASH_KEY",
    "SEAL_KIND",
    "ChainReport",
    "ChainStatus",
    "canonical_row_bytes",
    "compute_row_hash",
    "genesis_hash",
    "verify_chain",
]
