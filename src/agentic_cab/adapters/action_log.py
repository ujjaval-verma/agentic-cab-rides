"""JSONL action log, per-session file. See spec §8 + CLAUDE.md inv. 6, 7, 8.

Every row is hash-chained (`prev_hash`/`row_hash`, see core/audit_chain.py) after
redaction; docs/ARCHITECTURE.md "Tamper evidence" has the threat model.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Self, cast

import structlog

from agentic_cab.core.audit_chain import (
    PREV_HASH_KEY,
    ROW_HASH_KEY,
    SEAL_KIND,
    compute_row_hash,
    genesis_hash,
)
from agentic_cab.core.paths import session_log_path

# Tightened phone matcher: must look like an actual phone number, not an ISO
# date (`2026-05-19`) or a digit run inside a ULID / hex idempotency key.
# Accepts three shapes:
#   1. E.164-ish with explicit "+" country code: `+1 555-123-4567`
#   2. North-American parenthesised area code: `(555) 123-4567`
#   3. Plain 3-3-4 with separators: `555-123-4567`, `555.123.4567`, `555 123 4567`
# A date like `2026-05-19` has groups of 4-2-2 (not 3-3-4) and so cannot match.
_PHONE = re.compile(
    r"\+\d[\d\-\.\s\(\)]{7,}\d"
    r"|\(\d{3}\)[\s\-\.]?\d{3}[\s\-\.]?\d{4}"
    r"|\b\d{3}[\s\-\.]\d{3}[\s\-\.]\d{4}\b"
)
# Match sequences of 2+ capitalised words that look like proper names
# (e.g. "Sarah Smith", "John van der Berg").  The regex stops at hyphens
# used as separators (plate numbers like "ABC123" are not capitalised words).
_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")
# Keys whose string values are raw address text and must be redacted (inv. 8).
_ADDRESS_STRING_KEYS = frozenset({"pickup_address", "dropoff_address", "query"})


def _redact_address(addr: dict[str, Any]) -> dict[str, Any]:
    """Drop raw text; keep only formatted/lat/lng/confidence (spec §8 PII rule)."""
    return {
        "formatted": addr.get("formatted", ""),
        "lat": addr.get("lat"),
        "lng": addr.get("lng"),
        "confidence": addr.get("confidence"),
    }


def _redact_route(route: dict[str, Any], *, names: bool = False) -> dict[str, Any]:
    """Keep each stop as exactly {formatted, lat, lng}; drop every other stop key.

    This is safe because discover_options takes each stop verbatim from the
    session's geocode ledger (the model passes only an opaque geocode_id), so
    `formatted`, lat and lng are geocoder output, not user-typed text (inv. 8). Any
    other key (e.g. `raw`) could carry user text and is dropped. The phone rule
    still runs over `formatted` as a backstop.
    """
    out: dict[str, Any] = {}
    for k, v in route.items():
        if k in ("pickup", "dropoff") and isinstance(v, dict):
            stop = cast(dict[str, Any], v)
            out[k] = {
                "formatted": redact(stop.get("formatted", ""), names=names),
                "lat": stop.get("lat"),
                "lng": stop.get("lng"),
            }
        else:
            out[k] = redact(v, names=names)
    return out


def _redact_summary_title(value: str) -> str:
    """Apply name + phone redaction to a summary_title string (spec §8 + inv. 8).

    summary_title may contain driver names or vehicle plate numbers from a real provider.
    Strip them at the log boundary rather than trusting each adapter to sanitise.
    """
    value = _NAME.sub("[redacted-name]", value)
    return _PHONE.sub("[redacted-phone]", value)


def redact(payload: Any, *, names: bool = False) -> Any:
    """Walk a JSON-shaped payload, redact PII at known address fields + phone-shaped substrings.

    With `names=True` every string leaf also goes through the proper-name rule (before
    the phone rule). The action log keeps the default — its rows are structured and
    name-shaped text there is confined to `summary_title`. Chat history is free text,
    so its writer turns names on.
    """
    if isinstance(payload, dict):
        typed = cast(dict[str, Any], payload)
        out: dict[str, Any] = {}
        for k, v in typed.items():
            if k in ("pickup", "dropoff") and isinstance(v, dict) and "raw" in v:
                out[k] = _redact_address(cast(dict[str, Any], v))
            elif k == "route" and isinstance(v, dict):
                out[k] = _redact_route(cast(dict[str, Any], v), names=names)
            elif k == "summary_title" and isinstance(v, str):
                out[k] = _redact_summary_title(v)
            elif k in _ADDRESS_STRING_KEYS and isinstance(v, str):
                out[k] = "[redacted-address]"
            else:
                out[k] = redact(v, names=names)
        return out
    if isinstance(payload, list):
        return [redact(x, names=names) for x in cast(list[Any], payload)]
    if isinstance(payload, str):
        if names:
            payload = _NAME.sub("[redacted-name]", payload)
        return _PHONE.sub("[redacted-phone]", payload)
    return payload


# One lock for every JSONLActionLog instance in the process: the chain head is read
# from the file tail and the new row appended under it, so two writers (threads or
# instances) on one session can never fork the chain. Cross-process writers to one
# session are not supported; each session belongs to one process.
_CHAIN_LOCK = threading.Lock()
_TAIL_CHUNK = 4096

_log = structlog.get_logger(__name__)


def _last_line(path: Path) -> str | None:
    """Return the last non-blank line of `path` by reading backwards, or None."""
    try:
        f = path.open("rb")
    except FileNotFoundError:
        return None
    with f:
        pos = f.seek(0, os.SEEK_END)
        buf = b""
        while pos > 0:
            step = min(_TAIL_CHUNK, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            stripped = buf.rstrip()
            if b"\n" in stripped:
                return stripped.rsplit(b"\n", 1)[1].decode("utf-8", errors="replace")
        stripped = buf.strip()
        return stripped.decode("utf-8", errors="replace") if stripped else None


def _chain_head(path: Path, session_id: str) -> tuple[str, bool]:
    """The `prev_hash` for the next row, and whether the file's last row is a seal.

    A tail that is unparseable or has no `row_hash` (a torn write, a log from before
    the chain existed) yields an empty `prev_hash`: the verifier already reports the
    break at or before that line, and the writer must not take the app down over it.
    """
    last = _last_line(path)
    if last is None:
        return genesis_hash(session_id), False
    try:
        parsed: object = json.loads(last)
    except ValueError:
        return "", False
    if not isinstance(parsed, dict):
        return "", False
    tail = cast(dict[str, Any], parsed)
    head = tail.get(ROW_HASH_KEY)
    return (head if isinstance(head, str) else ""), tail.get("kind") == SEAL_KIND


class JSONLActionLog:
    def __init__(self: Self, log_dir: Path) -> None:
        self._dir = Path(log_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self: Self, session_id: str) -> Path:
        return session_log_path(self._dir, session_id)

    def emit(self: Self, row: dict[str, Any]) -> None:
        """Redact, normalise, chain-stamp and append `row`; never mutates the input.

        Order is fixed (inv. 8): the hash input is the already-redacted row in exactly
        its persisted JSON shape, so raw PII never reaches the digest.

        A row arriving after the session's seal (an in-flight web turn on an evicted
        session) is still appended, chained onto the seal, so no audit record is lost
        (inv. 6); the verifier reports it as "row after seal". The first such row
        also logs `action_log.emit_after_seal`.
        """
        sid = row.get("session_id")
        if sid is None:
            raise ValueError("row missing session_id")
        path = self._path(sid)
        stamped = cast(dict[str, Any], json.loads(json.dumps(redact(row), default=str)))
        stamped.pop(PREV_HASH_KEY, None)
        stamped.pop(ROW_HASH_KEY, None)
        with _CHAIN_LOCK:
            head, sealed = _chain_head(path, sid)
            stamped[PREV_HASH_KEY] = head
            stamped[ROW_HASH_KEY] = compute_row_hash(stamped)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(stamped, separators=(",", ":")) + "\n")
        if sealed:
            _log.warning(
                "action_log.emit_after_seal",
                session_id=sid,
                kind=stamped.get("kind"),
                action_id=stamped.get("action_id"),
            )

    def read(self: Self, session_id: str) -> list[dict[str, Any]]:
        path = self._path(session_id)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
