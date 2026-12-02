# Plan: record the session tail as a `session_cost` row (issue #40)

Nothing blocks this plan. It fits in 7 tasks and changes no gate, hook or invariant. Invariant 6 in `CLAUDE.md` keeps its wording: `session_cost` is a session-level row, not a fifth row kind on a gated action. `CLAUDE.md` is not edited; the new row is documented in `ARCHITECTURE.md`, as the issue asks.

**The issue's numbers don't match the test fixture.** The issue says "375,000 of 1,125,000 microcents (33%)". In [`tests/unit/test_cost_ledger_end_to_end.py`](../../tests/unit/test_cost_ledger_end_to_end.py), the seven model calls total 2,100,000. Confirm drains 1,125,000 (steps 0–4) and cancel drains 450,000 (step 5). The final text reply, step 6 at 525,000 (25%), is the part that is never logged. The tests below use the fixture's numbers. The issue text should be corrected.

## Goal

Model calls recorded on the session `CostMeter` after the last gated drain are lost today: the final reply, and any read-only turns that follow. Fix this by draining the meter into one `session_cost` row at the three places a session ends: REPL exit, scenario end, and web session eviction. After that, every recorded call appears on exactly one row, either a gated `outcome` row or a `session_cost` row, and a test proves the totals match. Then write the cost-ledger section of the writeup, including what the ledger cannot attribute.

## Acceptance criteria

- [ ] On REPL exit, scenario end, and web session eviction, remaining meter contents are emitted as a `session_cost` row (outside the four-row gated contract, documented in ARCHITECTURE).
- [ ] Conservation test: total recorded across all model calls == sum of outcome-row costs + `session_cost` rows, for a multi-turn session with read-only and gated tools.
- [ ] `docs/WRITEUP.md` gains a cost-ledger section, including attribution limits.

## Invariants touched

- **1 (layer direction).** The new helper `emit_session_cost` lives in the agent layer and takes only ports (`CostMeter`, `ActionLog`, `Clock`). The callers sit above it: CLI (`agent/chat.py::run_repl`), web (`web/app.py`) and the scenario runner. The pure row-building function goes in `core/pricing.py`, next to `price_call`, and does no I/O. No upward edges.
- **6 (four-row contract): preserved, not extended.**
  - `session_cost` is never part of a gated action. It is one row per session close, with its own fresh `action_id`. No `requested`, `verified`, `executed` or `outcome` row ever shares that id.
  - Gated tools still emit `requested` → `verified` → `executed` → `outcome`, and read-only tools still emit `requested` + `outcome`. Neither changes.
  - Every existing reader keeps working:
    - [`scenarios/invariants.py`](../../src/agentic_cab/scenarios/invariants.py): `_by_action` indexes `r["action_id"]`, so the row must carry one (giving it a ULID makes this safe). The per-action checkers look for a `requested` row and skip groups without one. `check_no_double_booking`, `check_provider_confirm_call_count` and `check_outcome_present` filter on `kind`, so they ignore it.
    - [`render/transcript.py`](../../src/agentic_cab/render/transcript.py), `scripts/replay.py` and `__main__` replay dump rows verbatim.
    - Web `GET /sessions/{id}/log` returns raw rows, and `app.js` already falls back to a generic label for unknown kinds.
  - The row reuses the outcome rows' cost field names (`llm_calls_since_last_action`, `cost_microcents_since_last_action`). Summing that field over all rows that have it gives the session total.
  - Task 5 pins this by running every `CHECKERS` entry over a log that contains `session_cost`.
- **7 (persistence split).** The row goes to the same append-only JSONL. Nothing moves into SQLite.
- **8 (PII).** The row holds only the model id, token counts and microcents, and it still passes through `redact()` in `JSONLActionLog.emit`.
- **9 (determinism).** Tests use the scripted Anthropic stub, `FrozenClock` and a seeded RNG, and assert hardcoded integer totals.
- **10 (money).** Integer microcents, the same convention as P8's `LLMCall.cost_microcents`. No floats.
- **11 (ULIDs).** The `session_cost` `action_id` comes from `new_action_id()`.
- **13/14.** No `TODO`s. Gaps go to `docs/FOLLOWUPS.md`. Logging uses structlog only.

## Tasks

1. **Shared cost fields and the `emit_session_cost` helper.**
   - Add a pure function `cost_fields(calls: list[LLMCall]) -> dict` to [`core/pricing.py`](../../src/agentic_cab/core/pricing.py). It returns the calls without `latency_ms`, plus their total.
   - Switch the `_emit_outcome` functions in [`tools/confirm.py`](../../src/agentic_cab/tools/confirm.py) and [`tools/cancel.py`](../../src/agentic_cab/tools/cancel.py) to use it. Output must be unchanged.
   - Add `src/agentic_cab/agent/session_cost.py::emit_session_cost(*, meter, log, clock, session_id, reason)`. It drains the meter. If the drain is empty it emits nothing and returns `None`. Otherwise it emits `{ts, session_id, action_id, kind: "session_cost", reason, llm_calls_since_last_action, cost_microcents_since_last_action}`. `reason` is one of `repl_exit`, `scenario_end`, `web_evicted`.
   - **Failing test first:** `tests/unit/test_session_cost.py`.
     - With two recorded calls, the helper emits exactly one row with the right total, a ULID `action_id` and no `latency_ms`, and leaves the meter empty.
     - With an empty meter it emits no row.
     - The existing `test_cost_ledger*.py` tests stay green after the refactor.
2. **Scenario end.**
   - In [`scenarios/runner.py`](../../src/agentic_cab/scenarios/runner.py), call `emit_session_cost(..., reason="scenario_end")` inside the existing `finally`, before `http_client.aclose()`, so error paths also flush.
   - Remove the stale "will drain it in a later slice" comment.
   - **Failing test first:** extend [`tests/unit/test_cost_ledger_end_to_end.py`](../../tests/unit/test_cost_ledger_end_to_end.py).
     - There is exactly one `session_cost` row, with `reason == "scenario_end"`, `cost_microcents_since_last_action == 525_000`, and one call of 700/70 tokens.
     - Update the module docstring.
3. **REPL exit.**
   - In [`agent/chat.py::run_repl`](../../src/agentic_cab/agent/chat.py), wrap `_repl_loop` in `try/finally` and emit `reason="repl_exit"`. This covers `/exit`, `/quit`, EOF, and a crash out of the loop.
   - Remove the stale P8 comment.
   - **Failing test first:** `tests/unit/test_chat_repl.py`. Use a stubbed `Anthropic` with known usage, a scripted `input_source` that runs one read-only turn and then exits, and a scripted channel.
     - The log ends with a `session_cost` row equal to that turn's hardcoded cost.
     - Run it once with `/exit` and once with EOF.
4. **Web session eviction.**
   - Give `_evict_stale_sessions` in [`web/app.py`](../../src/agentic_cab/web/app.py) a required keyword `log: ActionLog`.
   - On both the idle path and the LRU path, call `emit_session_cost(meter=state.meter, ..., reason="web_evicted")` before `del _sessions[sid]`.
   - Both callers (`POST /sessions`, `POST /chat`) pass a `JSONLActionLog(log_dir=_log_dir)`.
   - Make the parameter required, not defaulted, matching P8's rule against silent defaults.
   - **Failing test first:** in [`tests/unit/test_web_app_routes.py`](../../tests/unit/test_web_app_routes.py), record a call on a session's meter, advance a `FrozenClock` past `_SESSION_IDLE_TTL`, and run eviction.
     - The session's JSONL gains one `session_cost` row with `reason == "web_evicted"` and the right total.
     - Same check for the LRU-overflow path.
     - A session pinned by a pending confirmation emits nothing.
     - Update the three existing `_evict_stale_sessions(clock)` call sites.
5. **Conservation test.**
   - New file `tests/unit/test_cost_conservation.py`. It runs `run_scenario` with the scripted stub over several turns:
     - Turn 1: geocode ×2, discover, prepare, confirm.
     - Turn 2: `track_booking` and `list_active_bookings` (read-only), then cancel.
     - Turn 3: read-only only (`list_active_bookings`), then a final text reply.
   - Each step has a distinct token count.
   - Assert that the hardcoded sum of every model call equals the sum of `cost_microcents_since_last_action` over all `outcome` rows plus all `session_cost` rows.
   - Assert that each call's `(input_tokens, output_tokens)` appears exactly once across all rows, so a call can't be counted twice.
   - Assert that read-only `outcome` rows carry no cost fields.
   - Assert that every entry in `invariants.CHECKERS` evaluates to pass on these rows.
   - **This test is written first.** Before tasks 1–2 it fails on the 525k-style tail, which is the proof that the tail was being lost. It goes green after task 2.
6. **Architecture, phases and follow-ups docs.**
   - [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md):
     - Add a `session_cost` example to "Action log row shapes", marked outside the four-row contract.
     - Say when it is emitted, the empty-meter skip, and that its `action_id` never links to a gated action.
     - Rewrite the "under-counts" paragraph: the wrap-up call is now recorded at session close, but it is still not attributed to an action.
     - Add a note on the `ActionLog` port row and on row 6 of the invariant map.
   - [`docs/PHASES.md`](../PHASES.md): change the P8 invariant note "does not add a fifth kind" so it describes `session_cost` as a session-level row outside the per-action contract.
   - [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md):
     - Narrow the "session-scoped attribution" entry.
     - Add: process shutdown of the web server still loses undrained meter contents.
     - Add: an in-flight web turn on a session evicted by LRU records onto an orphaned meter (this ties to the existing interleaving entry).
     - Add: tail loss measured on real scenario runs needs a paid `make transcripts`.
   - **Test:** docs-only change; run `make verify` and the stray-md hook.
7. **WRITEUP cost-ledger section.** Add a new section to [`docs/WRITEUP.md`](../WRITEUP.md) covering:
   - What the ledger is.
   - The dated price table and microcent units.
   - The drain points: gated `outcome` rows and `session_cost`.
   - The tail-loss number: 525,000 of 2,100,000 microcents (25%) in the stubbed fixture, now recovered as `session_cost`. A real-run figure is deferred because it needs paid API calls.
   - Attribution limits:
     - session-scoped over-counting and under-counting;
     - first-taker-wins when two gated calls come in one response;
     - billed-but-unrecorded SDK retries;
     - web interleaving;
     - shutdown loss.
   - The invariant 9 reproducibility caveat.
   - **Test:** docs-only; `make verify`.

risk: concurrency

The concurrency risk is in task 4. On the web, eviction drains a meter that a still-running turn on an LRU-evicted session could write to. Pending-gate sessions are already pinned, so the remaining window is a turn that is mid-model-call. This plan does not add per-session serialization; that gap is recorded in follow-ups.

## Out of scope

- Per-action or per-turn cost attribution. The meter stays session-scoped.
- Regenerating `transcripts/`, which makes real, paid API calls.
- Measuring tail loss on real scenario runs. The writeup reports the stubbed figure and points to a follow-up.
- Flushing the meter on web server shutdown (lifespan hook), and per-session turn serialization on the web.
- Recording SDK calls that are billed but raise.
- Publishing `session_cost` to the SSE bus. The bus is closed at eviction.
- Any change to `CLAUDE.md` invariant 6, to gates, to idempotency or to fingerprinting.

## Self-check

- AC1 (`session_cost` at REPL exit, scenario end and web eviction, documented in ARCHITECTURE): covered by tasks 1, 2, 3, 4 and 6.
- AC2 (conservation test, multi-turn, read-only and gated tools): covered by task 5, which builds on tasks 1–2.
- AC3 (WRITEUP cost-ledger section with attribution limits): covered by task 7, with supporting docs in task 6.
