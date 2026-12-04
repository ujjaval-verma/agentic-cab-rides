# Plan: log only the exception type in `track_booking` outcome rows (#115)

## Goal

When the provider raises `ValueError` in `track_booking`, the `outcome` row should name the exception type and never include its text.

The cause is `_emit_error(str(exc))` in [`src/agentic_cab/tools/track.py`](../../src/agentic_cab/tools/track.py).

**What the agent receives:** the same type name, as `{"status": "error", "error": "ValueError"}`. Tool results are saved in the chat history, where redaction cannot recognise an address in free text, so returning the full message would only move the leak. `geocode_address` already returns the type name only.

## Acceptance criteria

- [ ] When the provider raises in `track_booking`, the `outcome` row carries the exception type name, not its text.
- [ ] A test raises a `ValueError` whose message contains an address and checks that the address is not in the log.
- [ ] The matching entry in `docs/FOLLOWUPS.md` is removed.

## Invariants touched

- **8 (PII redaction):** provider exception text no longer reaches the action log, or the chat history through the tool result. `redact()` is unchanged.
- **6 (action log rows):** `track_booking` still emits `requested` and `outcome` with the same fields. Only the value of `error` changes.

## Tasks

### 1. Log and return the exception type

**Files:**
- [`tests/unit/test_tool_track.py`](../../tests/unit/test_tool_track.py)
- [`src/agentic_cab/tools/track.py`](../../src/agentic_cab/tools/track.py)

**Failing test first:** extend `test_track_provider_error_leaves_store_untouched`, which currently expects the exception text in the result. Make the provider raise `ValueError("no driver near 12 Elm St")`. Keep the store assertions, and assert that:
- the result is `{"status": "error", "error": "ValueError"}`
- the rows are `requested`, `outcome`
- the outcome has `status == "error"` and `error == "ValueError"`
- `"12 Elm St"` appears nowhere in the session's log file text

**Implement:** replace `_emit_error(str(exc))` with `_emit_error(type(exc).__name__)`. Leave the `unknown booking: <id>` error as it is: the tool writes that text itself, and it contains only the booking id.

**Verify:** run `make verify`, then `make test`.

### 2. Remove the follow-up

**File:** [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md)

**Test:** none, docs only.

**Change:** delete the entry "`track_booking` `outcome` rows can carry exception text in `error`".

## `risk:` none

## Out of scope

- Provider exceptions other than `ValueError`. `track_booking` does not catch them, so they write no `outcome` row and no exception text to the action log. Adding that row would be a separate change.
- Exception text in structlog diagnostics.
- Rewriting existing log files.
