# Plan: hash-chained, tamper-evident action log with an offline verifier (#55)

This plan needs 7 tasks. It does not change the `ActionLog` port signature, the gate, any hook, or any invariant. The seal is a new session-level row, the same kind of row as the existing `session_cost`.

## 1. Goal

Every action-log row gets a hash that links it to the row before it, and each session file ends with a seal row. An offline verifier (`make audit-verify SESSION=<id>`) then detects any edited, deleted, inserted or reordered row and names the first broken one. This is the books-and-records analogue. It is tamper-evident, not tamper-proof, because nothing is anchored outside the file.

## 2. Acceptance criteria (verbatim)

- Each row carries `prev_hash` and `row_hash` (sha256 over canonical JSON); a session-end seal row records the final hash.
- `make audit-verify SESSION=<id>` reports OK, or the first broken row for an edited, deleted, inserted, or reordered row (tests for each).
- ARCHITECTURE documents the threat model (tamper-evident, not tamper-proof; no external anchoring).

## 3. Invariants touched ([CLAUDE.md](../../CLAUDE.md))

- **1 Layer direction.** The chain logic is a pure module, `core/audit_chain.py`. Three things import it, all downward edges:
  - `adapters/action_log.py`, the writer.
  - `agent/session_seal.py`, which uses ports and core only, like `agent/session_cost.py`.
  - `scripts/audit_verify.py`.

  The agent never imports the adapter. `tests/unit/test_import_boundaries.py` stays green without changes.
- **6 Four row kinds per gated action.** The seal is a session-level row, `kind: "session_seal"`, outside the per-action contract, exactly like `session_cost`. It carries a fresh ULID `action_id` that no `requested`, `verified`, `executed` or `outcome` row shares. So:
  - `scenarios/invariants.py::_by_action` groups it alone. `check_four_row_pattern` and the other checkers look for a `requested` row first, so they skip it. `check_no_double_booking` and `check_provider_confirm_call_count` filter on `kind == "executed"`.
  - The per-tool assertions in `tests/unit/test_tool_*.py`, `test_gated.py` and `test_confirm_dedup.py` (`[r["kind"] for r in rows] == [...]`) never close a session, so no seal appears there and they are unchanged.
  - Only tests that close a session see the extra row, and Task 4 updates them: `test_chat_repl.py` (`rows[-1]` is `session_cost`), and in `test_web_app_routes.py` the emit-kinds check `== ["session_cost"]` and `_assert_one_evicted_session_cost_row`.
  - Cost conservation is unaffected because the seal has no cost fields.
  - The ARCHITECTURE invariant-map row for 6 gets one sentence, mirroring the existing `session_cost` sentence. The CLAUDE.md wording stays as it is.
- **7 Persistence split.** The chain lives in the same JSONL files. Nothing moves to SQLite. The writer still holds no file handle: it reads the chain head from the file tail on each emit.
- **8 PII redaction at the log boundary.** The order inside `JSONLActionLog.emit` is fixed:
  1. `redact(row)`.
  2. Normalise through `json.loads(json.dumps(..., default=str))`, so the hash covers exactly the persisted shape.
  3. Overwrite any caller-supplied `prev_hash` or `row_hash`.
  4. Set `prev_hash`.
  5. Compute `row_hash`.
  6. Write the line.

  Raw PII never reaches the hash input, and the hashes are digests of rows that are already redacted. A test pins this order.
- **9 Determinism.** Hashes are a pure function of the rows that are already deterministic. The seal uses the injected `Clock` and `new_action_id()`, the same sources as `session_cost`.
- **11 ULIDs.** The seal's `action_id` is a ULID. The verifier validates `SESSION` with `parse_session_id`, as `scripts/replay.py` does.
- **13 / 14.** No TODOs (follow-ups go to `docs/FOLLOWUPS.md`). The seal helper logs failures through structlog. `print`/`stdout` is used only in `scripts/`.
- **15 Public repo.** Test fixtures are synthetic. A hash cannot be reversed to PII because the hash input is already redacted.
- **2, 3, 4, 5** are not touched. `tools/gated.py`, `run_gated`, `core/fingerprint.py` and the idempotency code are unchanged.

## 4. Tasks (failing test first in each)

**Design:**

- **Hash input.** `row_hash = sha256(canonical_row_bytes(row without row_hash))`, where `canonical_row_bytes = json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()`. It deliberately does not reuse `fingerprint.canonical_json`: that function applies NFC folding, which suits address equivalence but would let a code-point edit pass audit. `fingerprint.py` is not modified.
- **Genesis.** The first row's `prev_hash` is `sha256("agentic-cab-action-log:v1:" + session_id)`. This binds the chain to its session, so a file copied or renamed to another session breaks at row 1.

**Where a session ends (seal sites):**

| Surface | Session end | Seal written |
|---|---|---|
| REPL | `composition.py::run_repl` `finally` (`/exit`, `/quit`, EOF, crash) | after `emit_session_cost`, `reason="repl_exit"` |
| Scenario | `scenarios/runner.py::run_scenario` inner `finally` | after `emit_session_cost`, `reason="scenario_end"` |
| Web, idle or LRU eviction | `web/app.py::_evict_session` | after `emit_session_cost`, `reason="web_evicted"` |
| Web, server shutdown | `web/app.py::_lifespan` `finally` (today no close hook runs here) | each live session, `reason="web_shutdown"`, before `deps.aclose()` |

A process killed with SIGKILL writes no seal. The verifier reports that file as `UNSEALED`, not OK.

### Task 1: Pure chain module

- **Files:** `src/agentic_cab/core/audit_chain.py` (new, stdlib only, pyright strict)
- **Contents:**
  - `ROW_HASH_KEY`, `PREV_HASH_KEY`, `SEAL_KIND = "session_seal"`
  - `genesis_hash(session_id)`, `canonical_row_bytes(row)`, `compute_row_hash(row)`
  - `verify_chain(session_id, lines: list[str]) -> ChainReport`. `ChainReport` is a frozen dataclass: `status` (`ok` / `broken` / `unsealed`), `rows`, `first_broken_line`, `reason`, `final_hash`.
- **Verifier rules, line by line:**
  - Blank or unparseable line: broken.
  - `session_id` differs from the session being checked: broken.
  - `prev_hash` differs from the expected value: broken. This is how deletion, insertion and reordering show up.
  - Recomputed hash differs from `row_hash`: broken (an edit).
  - Any row after a seal: broken.
  - A seal whose `final_hash` differs from its `prev_hash`, or whose `row_count` differs from the line number minus 1: broken.
  - A file that ends without a seal: `unsealed`.
- **Failing tests first:** `tests/unit/test_audit_chain.py`, with chains built by hand covering:
  - intact and sealed: OK
  - edited row k: broken at k (row_hash mismatch)
  - edited row k with its hash recomputed: broken at k+1
  - deleted row k: broken at k
  - deleted last row before the seal: broken at the seal
  - inserted duplicate row: broken at the insertion point
  - two adjacent rows swapped: broken at the first of them
  - seal removed: `unsealed`
  - row appended after the seal: broken
  - torn last line: broken
  - foreign session's file: broken at 1

### Task 2: Writer stamps the chain after redaction

- **Files:** `src/agentic_cab/adapters/action_log.py`, `tests/unit/test_action_log.py`
- **`emit` behaviour:**
  - Under a module-level `threading.Lock`, it reads the last non-empty line of the session file by seeking backwards in chunks. That gives `prev_hash` (genesis if the file is absent).
  - It raises `SessionSealedError(ValueError)` if the last row is a seal.
  - It stamps the hashes (redact → normalise → `prev_hash` → `row_hash`) and appends.
  - It never mutates the caller's dict. The web `_BusActionLog` publishes that same dict to SSE.
- `read()` returns rows verbatim, hashes included.
- **Failing tests first:** `tests/unit/test_action_log_chain.py`:
  - Every persisted line verifies with `verify_chain`, and `row_hash` recomputed from the persisted line matches.
  - A row containing a phone number and a raw `pickup_address`: the persisted row is redacted and its hash recomputes over the redacted form (pins invariant 8 ordering).
  - Caller-supplied `prev_hash`/`row_hash` are overwritten.
  - Two `JSONLActionLog` instances emitting to one session keep a single chain.
  - 8 threads × 50 emits on one session: the chain verifies.
  - Emit after a seal raises.
  - The input dict is not mutated.
- **Existing test to update:** `test_log_valid_ulid_round_trips` compares the row with the chain keys removed.

### Task 3: Seal helper (agent layer, ports only)

- **Files:** `src/agentic_cab/agent/session_seal.py` (new)
- **Signature:** `emit_session_seal(*, log: ActionLog, clock: Clock, session_id: str, reason: SessionSealReason) -> dict | None`, where `SessionSealReason = Literal["repl_exit", "scenario_end", "web_evicted", "web_shutdown"]`.
- **Behaviour:**
  - It reads the rows through the port's existing `read`.
  - If there are no rows, it writes no seal and creates no file. This mirrors "empty meter, no row" and keeps `test_web_app_routes.py`'s "fresh session has no file" assertion true.
  - Otherwise it emits `{"ts", "session_id", "action_id": new_action_id(), "kind": "session_seal", "reason", "row_count": len(rows), "final_hash": rows[-1]["row_hash"]}`.
  - It never raises; failures go to structlog as `session_seal.emit_failed`, matching `session_cost`'s failure policy. A race between `read` and `emit` is caught by the verifier's seal-consistency check.
- **Failing tests first:** `tests/unit/test_session_seal.py`:
  - One seal on a non-empty log, and its `final_hash` equals the prior `row_hash`.
  - An empty session writes nothing.
  - A failing emit is logged and not raised.
  - A second seal attempt is logged and not raised.
  - The resulting file reports `ok`.

### Task 4: Seal at REPL exit, scenario end and web eviction

- **Files:** `src/agentic_cab/composition.py` (`run_repl` `finally`), `src/agentic_cab/scenarios/runner.py` (inner `finally`), `src/agentic_cab/web/app.py` (`_evict_session`). Each calls `emit_session_seal` right after `emit_session_cost`, so the seal is the last row.
- **Failing tests first:**
  - `test_chat_repl.py`: the last row is `session_seal` with `reason == "repl_exit"`; the `session_cost` row is found by kind; `verify_chain` is `ok`.
  - `test_scenario_runner_turn_ids.py`: the last row is `session_seal` with `reason == "scenario_end"`.
  - `test_scenario_runner_session_cost_failure.py`: a failing `session_cost` emit still leaves a sealed, verifiable log.
  - `test_web_app_routes.py`: emit kinds are `["session_cost", "session_seal"]`; `_assert_one_evicted_session_cost_row` expects `["session_cost", "session_seal"]`; the pinned session gets no seal; LRU survivors still `== []`.

### Task 5: Seal live web sessions at app shutdown

- **Files:** `src/agentic_cab/web/app.py` (`_lifespan` `finally`: for each sid in `app.state.sessions`, `emit_session_seal(..., reason="web_shutdown")` before `deps.aclose()`)
- **Failing test first:** in `tests/unit/test_web_app_routes.py`, under a `TestClient` context, mint a session, emit one row through `app.state.deps.action_log`, and exit the context. The file ends with a `web_shutdown` seal and verifies `ok`. A session with no rows gets no file.

### Task 6: Offline verifier script and Makefile target

- **Files:**
  - `scripts/audit_verify.py`: validates the id with `parse_session_id` (exit 2 if invalid), resolves the path through `RuntimeSettings.from_env` and `session_log_path` (exit 1 if there is no log), reads raw lines and calls `verify_chain`.
  - Output: `OK <n> rows, sealed, final_hash=<h>` (exit 0); `BROKEN at row <line>: <reason>` (exit 1); `UNSEALED: chain intact through row <n>; trailing deletion cannot be ruled out` (exit 3).
  - `Makefile`: new `audit-verify` target with the `SESSION` usage guard and `$(UV) run python scripts/audit_verify.py "$(SESSION)"`; added to `.PHONY`; a `## ` help line so `make help` lists it.
- **Failing tests first:** `tests/unit/test_audit_verify_script.py`, modelled on `test_replay_script.py`. Each case writes a real log through `JSONLActionLog` and `emit_session_seal`, then changes the file:
  - intact: OK
  - **edited** row: BROKEN at that row
  - **deleted** row: BROKEN at that position
  - **inserted** row: BROKEN at that position
  - **reordered** rows: BROKEN at the first moved row
  - seal stripped: UNSEALED (exit 3)
  - invalid id: exit 2
  - missing log: exit 1
  - env dirs are honoured
  - `test_makefile_audit_verify_quotes_session`

### Task 7: Documentation

- **Files:**
  - `docs/ARCHITECTURE.md`:
    - A new "Tamper evidence" subsection under "Action log row shapes", covering the chain fields, the genesis, the hash input and why it is not NFC-folded, the seal row shape, the session-end seal sites (the four rows from the table above), and the verifier's exit codes.
    - The threat model:
      - Tamper-evident, not tamper-proof. Anyone with write access can rewrite the whole chain and seal, because there is no external anchoring, no signing and no WORM storage.
      - Detects partial edits, deletions, insertions, reordering, rows appended after the seal, and files moved between sessions.
      - Truncation is detectable only for sealed sessions; a crashed session reports `UNSEALED`.
      - Logs written before this change report broken at row 1.
    - Updates to the `ActionLog` port row and to invariant-map rows 6 and 8.
  - `CLAUDE.md`: one line in "Golden commands", `make audit-verify SESSION=<id>`. No invariant text changes.
  - `docs/FOLLOWUPS.md`: the entries listed in section 6.
- **Failing test first:** none (docs only). `scripts/check_links.py` and the pre-commit hooks must pass.

## 5. Risk

`risk: concurrency`

The chain head is read, modified and written back on every emit. The web app shares one `JSONLActionLog` across all sessions. Emits run synchronously on the event loop today (no `to_thread` or executor exists), but the plan still adds a lock and a threaded test. Writes to one session's file from more than one process are not supported; that is safe by construction today because each session belongs to one process. The plan does not touch the gate, idempotency or fingerprint code.

## 6. Out of scope

- External anchoring: signing, RFC 3161 timestamps, publishing the final hash, WORM storage.
- Chaining across sessions, and chaining the chat history (`*.chat.jsonl`).
- Migrating or re-sealing logs written before this change.
- Regenerating `transcripts/*.md`, which needs a live model; the chain fields will appear in them on the next `make transcripts`.
- A scenario-YAML `chain_intact` invariant checker.
- Emitting `session_cost` at web shutdown (it is missing there today, unrelated to this issue).
- An in-flight web turn on a session that LRU eviction has already sealed: its late emit raises `SessionSealedError`, and the verifier would flag such a row. This race also affects `session_cost` today.
- The last three items go to `docs/FOLLOWUPS.md`.

## 7. Self-check

Task 2 stamps every row with `prev_hash`/`row_hash`, and Tasks 3–5 write the seal row recording the final hash at all four session-end sites (criterion 1). Tasks 1 and 6 cover `make audit-verify`, with a test each for edited, deleted, inserted and reordered rows (criterion 2). Task 7 documents the threat model (criterion 3).
