# Plan: log only the exception type in gated outcome rows (#113)

## Goal

When a confirm or cancel fails after approval, its `outcome` row should name the exception type and never include the exception's text.

The cause is one line in `run_gated` ([`src/agentic_cab/tools/gated.py`](../../src/agentic_cab/tools/gated.py)): `recorder.fail(str(e))`. Failures elsewhere in a gated action are closed by `ActionRecorder.__exit__`, which already logs only the type name.

## Acceptance criteria

- [ ] `outcome` rows for failed confirm and cancel actions carry the exception type name, not its text.
- [ ] A test raises an exception whose message contains an address and checks that the address is not in the log.

## Invariants touched

- **8 (PII redaction):** exception text no longer reaches the action log from gated tools. `redact()` is unchanged; it cannot recognise an address inside a free-text error string.
- **6 (four-row action log):** row kinds, order and fields stay the same. Only the value of `error` on failed outcomes changes.
- **2 and 5 (gate, idempotency):** the same exception is still re-raised, and the claim is released or kept exactly as before.

## Tasks

### 1. Log the exception type in `run_gated`

**Files:**
- [`tests/unit/test_tool_confirm.py`](../../tests/unit/test_tool_confirm.py)
- [`tests/unit/test_tool_cancel.py`](../../tests/unit/test_tool_cancel.py)
- [`src/agentic_cab/tools/gated.py`](../../src/agentic_cab/tools/gated.py)

**Failing tests first:**
- **Confirm:** rework `test_provider_exception_closes_log_with_outcome`, which currently asserts that the exception text is in the row. Parametrize it over a failure in `sim.confirm` and one in `store.put_booking`, each raising `RuntimeError("12 Elm St")`.
- **Cancel:** add the same test for `sim.cancel` and `store.put_booking`. Book the ride before patching.
- **Both tests assert that:**
  - the original exception still reaches the caller
  - the action's rows are `requested`, `verified`, `outcome`
  - the outcome has `status == "error"` and `error == "RuntimeError"`
  - `"12 Elm St"` appears nowhere in the session's log file text

**Implement:** replace `recorder.fail(str(e))` with `recorder.fail(type(e).__name__)`. Keep the `except` block, so the outcome row is still written before the claim is released.

**Verify:** run `make verify`, then `make test`.

### 2. Narrow the matching follow-up

**File:** [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md)

**Test:** none, docs only.

**Change:** the entry "Tool `outcome` rows can carry exception text in `error`" covers all tools. Narrow it to `track_booking`, which still logs `str(exc)` when the provider raises `ValueError`.

## `risk:` none

## Out of scope

- `track_booking`'s error text. It is not a gated action, and task 2 keeps it recorded as a follow-up.
- Exception text and tracebacks in structlog diagnostics.
- Exceptions raised to the caller, which keep their full message.
- Rewriting existing log files.
