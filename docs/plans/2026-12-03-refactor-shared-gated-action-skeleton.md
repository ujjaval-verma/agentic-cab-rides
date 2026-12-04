# Plan: #44, shared gated-action skeleton that always closes its `action_id`

> **Scope check:** 6 tasks. No git-hook, `CLAUDE.md`, schema or port change is needed. Two behaviours to accept before starting:
>
> - **A crashed cancel now blocks retries.** Criterion 2 makes cancel treat an unfinished claim as `in_progress`, as confirm already does. If the process dies while a cancel is open, that cancel stays blocked until the ride's status or fee changes. Today it prompts again. Expiring stale claims is a follow-up.
> - **Releasing after a provider exception relies on the provider honouring `idempotency_key`.** A timeout may hide a successful call. The retry sends the same key, so a conforming provider returns the same booking.

## Goal

`confirm_booking` and `cancel_booking` share one claim, gate, execute and finalize path. Every `requested` row gets an `outcome` row, and a failed provider call can be retried.

## Acceptance criteria

- One `run_gated(...)` skeleton (claim → gate → release-on-decline → execute → finalize) used by confirm and cancel; an `ActionRecorder` guarantees an `outcome` row for every `requested` row, including on exceptions.
- Cancel returns `in_progress` for a concurrently claimed key without calling the provider (test).
- A provider exception after claim releases or marks the key failed so a retry can proceed (test); behavior documented in ARCHITECTURE.
- `executed.latency_ms` is measured from an injected monotonic clock, not hardcoded 0.

## Gaps in current code

| Gap | Still present? | Where |
|---|---|---|
| Duplicated emit and executed logic | Yes | `confirm_booking` and `_handle_claim_shortcircuit` in `src/agentic_cab/tools/confirm.py`; `cancel_booking` in `src/agentic_cab/tools/cancel.py` |
| Cancel ignores `in_progress` claims | Yes. It falls through to a second gate prompt, then `provider.cancel` | `cancel_booking` |
| Provider exception leaves the key `in_progress` | Yes, in both tools. The `except` blocks log an outcome but never release | `confirm_booking`, `cancel_booking` |
| `quote_cancel_fee` raises with no outcome | Partly fixed. A non-cancellable status now returns `NotCancellable`, but any other raise still leaves no outcome | `cancel_booking` |
| Same missing outcome in confirm (not listed in the issue) | Yes, for raises from `discover`, `prepare`, the channel or the store before execution | `confirm_booking` |
| `latency_ms` hardcoded to 0 | Yes, at four sites | `_handle_claim_shortcircuit`, `confirm_booking`, `cancel_booking` (twice) |

## Invariants touched

- **1 Layering.** The new `tools/gated.py` imports only `core/*`. `test_import_boundaries.py` covers it.
- **2 Gate.** `run_gated` has the only `channel.request` call. Summaries are unchanged, and a recalled key still does not prompt again.
- **3 Fingerprint.** The check stays in `_validate_draft`, before `run_gated`. The provider call receives that same verified `Draft`.
- **4 Re-quote.** Confirm's re-quote stays before the claim. Cancel's re-read and re-quote stay between approval and `provider.cancel`.
- **5 Idempotency.** Key derivation is unchanged. Only the call that created a claim may release it, at most once, and never after the provider has returned.
- **6 Action log.** Row kinds and order are unchanged. An action that raises before verification logs `requested` + `outcome(error)`.
- **8 PII.** Newly covered exceptions log the exception type only, never its text.
- **9 Determinism.** Latency uses the existing `Clock.monotonic_ns`, which is deterministic under `FrozenClock`.

## Tasks

Each task is one commit and leaves `make verify` green.

### 1. Add `ActionRecorder`

**Files:** new `src/agentic_cab/tools/gated.py`, new `tests/unit/test_gated.py`

**Failing tests first:**
- An exception inside the recorder's `with` block propagates, and the log holds `requested` then `outcome(status="error")`. `error` is the exception type name.
- The same holds for `asyncio.CancelledError`.
- A block that already logged its outcome and then raises has exactly one outcome row.

**Implement:** a context manager that owns `action_id` and emits `requested` on entry. Its `verified`, `executed` and `outcome` methods produce today's row shapes, and `outcome` drains the cost meter. On exit it writes an error outcome if none was attempted.

### 2. Use the recorder in both tools

**Files:** `src/agentic_cab/tools/confirm.py`, `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_confirm.py`, `tests/unit/test_tool_cancel.py`

**Failing tests first:** each case re-raises and leaves exactly one outcome row.
- Confirm: `provider.discover` raises; `channel.request` raises.
- Cancel: `provider.quote_cancel_fee` raises on the first quote; it raises again on the re-quote after approval.

**Implement:** wrap each tool body in the recorder and delete the local emit helpers. Failures covered by today's `try` blocks keep `str(e)` as their error text, which existing tests assert.

### 3. Add `run_gated` and move confirm onto it

**Files:** `src/agentic_cab/tools/gated.py`, `src/agentic_cab/tools/confirm.py`, `tests/unit/test_tool_confirm.py`, `tests/unit/test_gated.py`

**Failing tests first:**
- `provider.confirm` raises once. Retrying the same draft prompts again, sends the same `idempotency_key`, and ends `confirmed` with one stored booking.
- `channel.request` raises or is cancelled. The key can be claimed again.
- The `executed` log write fails after the provider booked. A retry returns the same booking and does not call the provider again.
- `put_booking` fails after the provider booked. The claim is kept, and a retry returns `in_progress` without a provider call.
- `release_claim` itself fails. The original exception still reaches the caller.

**Implement this order in `run_gated`:**
1. Call `claim_or_recall`. A recalled key logs a replay and returns the stored booking.
2. If the caller passed a rejection instead of a `ConfirmationRequest`, reject. Task 4 uses this.
3. An `in_progress` key returns `in_progress`.
4. Call the gate. A decline releases the claim.
5. Run the optional post-approval check. A failure releases the claim.
6. Log `verified(ok)`, then call the provider.
7. Call `put_booking`, then `finalize_idempotency`, then log `executed`.
8. Run the tool's follow-up writes. For confirm these are `consume_draft` and `set_booking_intent_hash`.

Any exception or task cancellation before the provider returns releases the claim. A failed release is logged through structlog and does not replace the original exception.

Finalizing before `executed` and `consume_draft` is a deliberate reorder. It makes failures after the booking is saved recoverable. Confirm's recall path must keep repairing a missing `intent_hash`.

### 4. Move cancel onto `run_gated`

**Files:** `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_cancel.py`

**Failing tests first:**
- Hold one cancel open at the gate and start a second. The second returns `in_progress`, logs `requested`, `verified(rejected)`, `outcome`, and triggers no prompt or provider call. The first then completes with one `provider.cancel` call.
- `provider.cancel` raises once. A retry prompts again and ends `cancelled`.

**Regression test to add with them:** cancelling an already-cancelled booking returns `already cancelled` every time, including when an unfinished claim for that key already exists.

**Implement:**
- Pass the `NotCancellable` rejection into `run_gated`. Today that path claims a key and never releases it, so a plain `in_progress` check would turn the next call into `in_progress`. The rejection must come first, and must release only a claim this call created.
- Pass `_reread_and_requote` as the post-approval check. The provider gets the re-read booking.
- The pinned key and fingerprint tests must pass unedited.

### 5. Measure `executed.latency_ms`

**Files:** `src/agentic_cab/tools/gated.py`, `tests/unit/test_gated.py`

**Failing test first:** with a test clock that advances 250 ms during the provider call, the `executed` row has `latency_ms == 250`, for both confirm and cancel. A replayed row reports the measured recall time.

**Implement:** read `clock.monotonic_ns()` immediately before and after the provider call, excluding gate wait time. For a replay, measure from the claim to the stored-booking read.

### 6. Docs and final gates

**Files:** `docs/ARCHITECTURE.md`, `docs/FOLLOWUPS.md`, module docstrings in `confirm.py` and `cancel.py`, the docstring in `tests/unit/test_cost_ledger.py`

**Failing test first:** none; docs only.

- **ARCHITECTURE:**
  - Describe the `run_gated` order, and update the invariant 2, 5 and 6 audit rows, the `_emit_outcome` references, the latency example and the outcome statuses (add `cancelled` and `error`).
  - Add a table of what happens to the claim on decline, gate failure, provider exception, failure after the provider returns, and process crash.
  - State the limit on retry safety: a "now" ride retried in a later 10-minute bucket, or with a new nonce, gets a different key.
- **FOLLOWUPS, remove:** cancel's missing `in_progress` check, the pre-gate raise without an outcome, the hardcoded `latency_ms`, and the `consume_draft` / `finalize_idempotency` crash window.
- **FOLLOWUPS, add:** expiry for claims stranded by a process crash. Note that a web restart with a prompt open can also strand one, because the store closes before chat tasks are cancelled (#105).
- **Run** `make verify`, `make transcripts-ci` and the offline test `tests/scenarios/test_scenario_07_track_then_cancel_fee.py`.

`risk:` gate idempotency concurrency fingerprint

## Out of scope

- Expiring stranded claims, or a `failed` key state, which would need a schema change.
- Cancelling web chat tasks before shutdown (#105).
- Cost lost when the outcome log write itself fails (#41).
- Typed tool outcomes (#48) and confirm for non-ride intents (#45).
- An internal idempotency guard in `UberSimAdapter` (existing FOLLOWUPS entry).
- Replacing exception text in outcome rows that already carry it (existing FOLLOWUPS entry).
- Re-rendering committed transcripts (#83).

## Self-check

Every acceptance criterion is covered:

- **Criterion 1:** tasks 1 and 2 (`ActionRecorder`), tasks 3 and 4 (`run_gated` in both tools).
- **Criterion 2:** task 4, concurrent cancel test.
- **Criterion 3:** tasks 3 and 4 (retry tests), task 6 (ARCHITECTURE).
- **Criterion 4:** task 5.
