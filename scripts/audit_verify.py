"""Verify a session's hash-chained action log. Usage: python scripts/audit_verify.py <session_id>

Reads `<log dir>/<sid>.jsonl` (log dir from AGENTIC_CAB_LOG_DIR, default `logs`) and
walks its `prev_hash`/`row_hash` chain offline. Exit codes:

  0  OK: every row chains and the file ends with a consistent `session_seal` row
  1  BROKEN at the first row that fails (edit, deletion, insertion, reorder), or no log
  2  usage error or invalid session id
  3  UNSEALED: the chain is intact but has no seal, so a trailing deletion (or a crash
     before session end) cannot be ruled out

Tamper-evident, not tamper-proof: see docs/ARCHITECTURE.md "Tamper evidence".
"""

from __future__ import annotations

import os
import sys

from agentic_cab.core.audit_chain import verify_chain
from agentic_cab.core.ids import parse_session_id
from agentic_cab.core.paths import session_log_path
from agentic_cab.core.settings import RuntimeSettings


def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: python scripts/audit_verify.py <session_id>\n")
        return 2
    try:
        sid = parse_session_id(sys.argv[1])
    except ValueError:
        sys.stderr.write("invalid session_id: expected a 26-character uppercase ULID\n")
        return 2
    settings = RuntimeSettings.from_env(os.environ)
    log_path = session_log_path(settings.log_dir, sid)
    if not log_path.exists():
        sys.stderr.write(f"no log at {log_path}\n")
        return 1
    # Split on "\n" only: the writer escapes every other line separator, so any
    # other control character inside a line is content the hash must cover.
    lines = log_path.read_text(encoding="utf-8").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    report = verify_chain(sid, lines)
    if report.status == "ok":
        sys.stdout.write(f"OK {report.rows} rows, sealed, final_hash={report.final_hash}\n")
        return 0
    if report.status == "unsealed":
        sys.stdout.write(
            f"UNSEALED: chain intact through row {report.rows}; "
            "trailing deletion cannot be ruled out\n"
        )
        return 3
    sys.stdout.write(f"BROKEN at row {report.first_broken_line}: {report.reason}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
