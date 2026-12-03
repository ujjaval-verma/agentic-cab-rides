# Plan: #42, persist booking status from track; one status vocabulary

> **Scope check:** The plan has 8 tasks. It needs no gate, git-hook or CLAUDE.md invariant change. The cancel idempotency key and the cancel gate fingerprint keep the same inputs, `(booking_id, fee_cents, status_at_quote)`. Only where those values come from changes: they now come from the typed quote. Persistence lives in the track **tool**, as the criterion asks. The adapter's own `SqliteStateStore` dependency stays where it is; removing it is sibling issue #43.
>
> **Offline feasibility, flagged:** `make transcripts-ci` runs `render-transcripts --dry-run --assert-invariants`. In dry-run mode that command only checks that each `scenarios/*.yaml` has the required top-level keys. It makes no LLM call and no provider call. That is true for the existing six scenarios too. So the new scenario `scenarios/07_track_then_cancel_fee.yaml` runs in `transcripts-ci` offline exactly like the existing six. **Its rendered transcript `transcripts/07_track_then_cancel_fee.md` cannot be produced offline**, because `make transcripts` drives the live model. As the closest offline equivalent, the plan adds a deterministic scripted-agent test (task 7). It runs in `make test-fast` with no network and no API key. It drives the production tool handlers built by `build_scenario_runtime` from the same YAML, applies the same clock advance, and asserts the YAML's own invariants against the resulting action log. Rendering transcript 07 is left for a keyed `make transcripts` run (see Out of scope).

## Goal

`UberSimAdapter.track` (`src/agentic_cab/adapters/uber_sim/provider.py`, around line 199) returns `advance(...)` without saving the result. Nothing calls `StateStore.update_booking_status`. The stored status stays `requested` forever. As a result, the $5 fee for a driver who is already on the way and the "not cancellable" check for a ride in progress never fire in real flows.

`Booking.status` in `core/types.py` mixes two vocabularies: the platform words (`confirmed`, `driver_assigned`, `en_route`, `arrived`) and the simulator words (`requested`, `matched`). There is also a separate `BookingStatus` literal that only the simulator uses.

The cancel rules are written twice:

- `_ALREADY_TERMINAL` and `_NOT_CANCELLABLE` in `tools/cancel.py`.
- `UberSimAdapter._compute_fee`.

`quote_cancel_fee` raises `ValueError` for `in_progress` and `completed`. Because of that, `cancel_booking` raises before its own `_NOT_CANCELLABLE` check, and the action is never closed in the log.

After this change:

- There is one `BookingStatus` `StrEnum`: `requested`, `matched`, `driver_arriving`, `in_progress`, `completed`, `cancelled`, `failed`.
- There is one pure cancel policy in `core/`.
- `quote_cancel_fee` returns `CancelQuote | NotCancellable`.
- `track_booking` writes any status change to SQLite and appends a `booking_events` row. The write is a compare-and-set.
- Scenario 07, plus its offline twin test, shows the end-to-end path: track moves the ride to `driver_arriving`, then cancel charges the fee.

## Acceptance criteria

- The track tool persists the status the provider returns and appends a `booking_events` row on change.
- One `BookingStatus` enum in `core/types.py`; cancel eligibility/fee rules live in one place.
- Fee quote returns a typed `CancelQuote | NotCancellable` instead of raising.
- Scenario: track advances a ride to `driver_arriving`, then cancel charges the fee.

## Invariants touched

- **1 Layering.** Each new piece sits in its own layer:
  - `BookingStatus`, `CancelQuote` and `NotCancellable` go in `core/types.py`.
  - The policy function goes in a new `core/cancel_policy.py`, which imports only `core/types`.
  - Adapters and tools import downward from core.
  - `track_booking` receives the store as a `StateStore` port through `catalog.HandlerDeps`. No upward edge appears.
- **2 Structural gate.** The track write is not a user-intent mutation. It records a status the provider reported, so it is not gated, and `confirm_booking` and `cancel_booking` keep their `ConfirmationChannel` paths unchanged. On a `NotCancellable` quote, cancel rejects **before** the gate, as `_ALREADY_TERMINAL` and `_NOT_CANCELLABLE` do today. The recall short-circuit still runs first and still does not re-prompt. Decline still calls `release_claim`.
- **3 Fingerprint.** The draft fingerprint is not touched. The payload of `_cancel_fingerprint` is unchanged. Its `fee_cents` and `status_at_quote` inputs now come from the `CancelQuote`.
- **5 Idempotency.** The cancel key stays `key_factory(booking_id, fee_cents, status_at_quote)`, and `claim_or_recall` still runs before the status guard. For a `NotCancellable` quote, the key is derived with `fee_cents=0`. That matches today's `_compute_fee`, which returns `$0` for `cancelled` and `failed`, so the keys for terminal statuses come out byte-identical. `status_at_quote` is passed as `status.value` (a plain `str`) so the canonical JSON is unchanged. The only status values whose key changes are the retired words: `en_route` and `arrived` are now `driver_arriving`, and `confirmed` is now `requested`. No key using those words can be in flight across this deploy in a prototype with a local DB. The existing replay test, `test_cancel_idempotency_replay`, must stay green.
- **6 Four rows.** `track_booking` still emits `requested` and `outcome` only. The outcome result keeps its shape. Cancel on an in-progress ride now emits `requested`, `verified(rejected)` and `outcome(rejected)`; today it raises with no outcome row. The approved path is still `requested`, `verified`, `executed`, `outcome`.
- **7 Persistence split.** Status lives in `bookings.status` and the history in `booking_events`, both in SQLite as the invariant says. The action log stays JSONL. No new table and no schema change.
- **8 PII.** The `booking_events` payload is `{"from": <status>, "to": <status>}` only. It holds no address text or names.
- **9 Determinism.** The event timestamp comes from the injected `Clock`. The scenario clock advance is declared in the YAML and applied through `FrozenClock.tick`. No `datetime.now()` is added; the store's existing `updated_at` reads are not touched.
- **10 Money.** The fee is `Money(amount_cents=500, currency="USD")`. No float appears.
- **13 / 14.** No `TODO` and no `print()`. FOLLOWUPS entries are closed, not moved.

## Tasks

1. **One `BookingStatus` vocabulary.**
   - Files: `src/agentic_cab/core/types.py`, `src/agentic_cab/adapters/uber_sim/state_machine.py`, `src/agentic_cab/adapters/uber_sim/provider.py` (the `status="requested"` literal only), `src/agentic_cab/adapters/mock_appointment/provider.py`, `src/agentic_cab/adapters/state_store.py`, `tests/unit/test_types.py`, `tests/unit/test_uber_sim_state_machine.py`, `tests/unit/test_state_store.py`, and the test fixtures that build `Booking` with retired words (`test_tool_track.py`, `test_tool_list_active.py`, `test_readonly_tools_use_clock.py`, `test_action_log_tool_field.py`, `test_state_store_intent_hash.py`, `test_state_store.py`, `test_state_store_claim_or_recall_in_progress.py`, `tests/contract/test_restart_survival.py`).
   - Failing tests first:
     - `test_types.py` asserts that `{s.value for s in BookingStatus}` equals exactly the seven values above.
     - `Booking(status="en_route", ...)` raises `ValidationError`.
     - `Booking.status` is typed `BookingStatus`.
     - `TERMINAL_STATUSES == {COMPLETED, CANCELLED, FAILED}`.
     - `test_uber_sim_state_machine.py` asserts `driver_arriving` at 60 s, where it now asserts `en_route`.
     - `test_state_store.py` writes a raw `bookings` row with legacy status `confirmed` or `en_route` through SQL, and `get_booking` returns `REQUESTED` or `DRIVER_ARRIVING`.
   - Implement:
     - Use `class BookingStatus(StrEnum)`, so values compare equal to strings and JSON-serialise unchanged. Add a `TERMINAL_STATUSES` frozenset and delete the old literal.
     - The state machine moves to `requested` at 0 s, `matched` at 30 s, `driver_arriving` at 60 s, `in_progress` at 180 s and `completed` at 480 s. Its local `_TERMINAL` is replaced by the core set.
     - `MockAppointmentProvider.confirm` uses `requested`.
     - `SqliteStateStore.get_booking` maps legacy values through a private `_LEGACY_STATUS` dict before validation: `confirmed` to `requested`, `driver_assigned` to `matched`, and `en_route` and `arrived` to `driver_arriving`. This keeps existing `data/state.db` rows loadable. The SQL terminal filters (`'completed','cancelled','failed'`) are unchanged.

2. **Single cancel policy and typed quote results.**
   - Files: `src/agentic_cab/core/types.py`, new `src/agentic_cab/core/cancel_policy.py`, new `tests/unit/test_cancel_policy.py`.
   - Failing test first: `test_cancel_policy.py` is parametrised over **every** `BookingStatus` member, so adding a member without a rule fails.
     - `quote_for_status("bk-1", REQUESTED)` and `quote_for_status("bk-1", MATCHED)` give `CancelQuote(booking_id="bk-1", fee=Money(0, "USD"), status_at_quote=...)`.
     - `DRIVER_ARRIVING` gives a `CancelQuote` with `Money(500, "USD")`.
     - `IN_PROGRESS` and `COMPLETED` give `NotCancellable(reason="ride_in_progress" | "completed")`.
     - `CANCELLED` and `FAILED` give `NotCancellable(reason="already_terminal")`.
     - It never raises.
   - Implement:
     - Two frozen pydantic models in `core/types.py`:
       - `CancelQuote(booking_id, fee: Money, status_at_quote: BookingStatus)`.
       - `NotCancellable(booking_id, status_at_quote: BookingStatus, reason: Literal[...])`.
     - A pure `quote_for_status` in `core/cancel_policy.py`. It uses an exhaustive `match` with `assert_never`, so pyright strict catches a missing branch.

3. **Port and providers return `CancelQuote | NotCancellable`.**
   - Files: `src/agentic_cab/core/ports.py`, `src/agentic_cab/adapters/uber_sim/provider.py`, `src/agentic_cab/adapters/mock_appointment/provider.py`, `tests/contract/test_booking_provider_contract.py`, `tests/unit/test_uber_sim.py`, `tests/unit/test_mock_appointment_provider.py`, and the stub providers in `tests/unit/test_tool_track.py`, `test_readonly_tools_use_clock.py` and `test_action_log_tool_field.py`.
   - Failing tests first:
     - New contract test `test_quote_cancel_fee_is_typed_and_never_raises`. It runs for both providers.
       - After confirm, the quote is a `CancelQuote` whose `status_at_quote` equals the tracked status.
       - After cancel, the quote is a `NotCancellable` with `reason="already_terminal"`, and nothing is raised.
     - In `test_uber_sim.py`, `test_quote_cancel_fee_raises_for_active_ride` is rewritten to assert `NotCancellable` for `in_progress` and `completed`.
     - The fee table there is re-keyed to the new vocabulary, with 500 for `driver_arriving`.
   - Implement:
     - `BookingProvider.quote_cancel_fee(booking_id) -> CancelQuote | NotCancellable`. An unknown `booking_id` still raises `ValueError`; that is a lookup error, not a quote outcome.
     - In `UberSimAdapter`, delete `_compute_fee`. `quote_cancel_fee` and `cancel` both call `quote_for_status`. `cancel` on an already-terminal booking returns it unchanged, which keeps `test_cancel_after_cancel_is_no_op` green. `cancel` on `in_progress` or `completed` raises `ValueError`, as an adapter-boundary guard the tool never reaches.
     - `MockAppointmentProvider` uses the same policy.

4. **`cancel_booking` consumes the typed quote.**
   - Files: `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_cancel.py`.
   - Failing tests first:
     - (a) `test_cancel_in_progress_rejects_without_raising`. `store.put_booking` sets a booked ride to `IN_PROGRESS`. The result is `rejected`, the reason contains `in_progress`, and the rows are `requested`, `verified(rejected)`, `outcome`. There is no `executed` row and a spy channel is never called. Today this raises `ValueError`.
     - (b) `test_cancel_key_and_gate_bind_quote`. The booking is set to `DRIVER_ARRIVING`. A spy `key_factory` records `("bk-…", 500, "driver_arriving")`, and the gate's `details` carry `fee_cents=500` and `status_at_quote="driver_arriving"`.
     - (c) `test_cancel_fee_in_gate_summary` is rewritten. It no longer calls the deleted `UberSimAdapter._compute_fee`; it gets the expected fee from `quote_for_status`.
     - The existing `test_cancel_already_cancelled_short_circuits` (reason `already cancelled`) and `test_cancel_idempotency_replay` stay green without edits.
   - Implement:
     - Remove `_ALREADY_TERMINAL` and `_NOT_CANCELLABLE`.
     - Step 2: `quote = await provider.quote_cancel_fee(...)`. Then `status_at_quote = quote.status_at_quote.value`, and `fee_cents` is `quote.fee.amount_cents` for a `CancelQuote` and `0` for a `NotCancellable`.
     - Step 3 (key, then `claim_or_recall`, then the recall short-circuit) keeps its order.
     - Step 4 branches on `isinstance(quote, NotCancellable)`. It keeps today's reason strings: `already {status}`, and `cannot cancel; ride in status='{status}'`. These are rendered from `.value`, because a `StrEnum` `repr` would otherwise leak `<BookingStatus…>`.
     - The gate, fingerprint and execute steps use `quote.fee`.
     - Update the module docstring's algorithm steps to match.

5. **Compare-and-set status update in the store.**
   - Files: `src/agentic_cab/core/ports.py`, `src/agentic_cab/adapters/state_store.py`, `tests/unit/test_state_store.py`, plus the fake stores in `test_readonly_tools_use_clock.py`, `test_tool_confirm_in_progress.py` and `test_tool_list_active.py` (signature only).
   - Failing tests first, in `test_state_store.py`:
     - (a) `update_booking_status(id, MATCHED, event, expected_status=REQUESTED)` returns `True`, the stored status is `matched`, and there is exactly one `booking_events` row with the event's `kind` and `payload`. The test reads that row with `sqlite3` on `store.db_path`.
     - (b) The same call with `expected_status=REQUESTED` after the booking is `CANCELLED` returns `False`. The status stays `cancelled` and no event row is added. This covers a track racing a cancel.
     - (c) A call with no `expected_status` keeps today's unconditional behaviour, so `test_confirm_dedup.py` is unchanged.
   - Implement: `update_booking_status(booking_id, status, event, *, expected_status: BookingStatus | None = None) -> bool`. Inside a single `_write()` transaction, run `UPDATE … WHERE booking_id = ? [AND status = ?]`. Insert the event only when `rowcount == 1`, and return whether it did.

6. **`track_booking` persists the provider's status.**
   - Files: `src/agentic_cab/tools/track.py`, `src/agentic_cab/tools/catalog.py`, `tests/unit/test_tool_track.py`, `tests/unit/test_tool_catalog.py`, `tests/unit/test_readonly_tools_use_clock.py` (the call site).
   - Failing tests first, in `test_tool_track.py`, using a real `SqliteStateStore` on `tmp_path` and a stub provider:
     - (a) The stored status is `requested` and the provider returns `driver_arriving`. Afterwards the stored status is `driver_arriving` and there is one `booking_events` row, `kind="status_changed"`, payload `{"from": "requested", "to": "driver_arriving"}`, with `ts` equal to the frozen clock.
     - (b) When the provider returns the stored status, no event row is written.
     - (c) A second track with no change still leaves exactly one row.
     - (d) When the provider raises `ValueError`, the store is untouched and the error outcome is unchanged.
     - (e) When the booking is absent from the store, the result is still returned, nothing is written, and nothing is raised.
     - The rows are still exactly `requested`, `outcome`.
     - In `test_tool_catalog.py`, the `track_booking` handler is built with the session's store.
   - Implement:
     - Add a `store: StateStore` keyword.
     - Read `prior = store.get_booking(id)` before `provider.track`.
     - On success, if `prior is not None and booking.status != prior.status`, call `store.update_booking_status(id, booking.status, BookingEvent(ts=clock.now(), kind="status_changed", payload={"from": prior.status.value, "to": booking.status.value}), expected_status=prior.status)`.
     - A `False` return (a lost race) is logged through `structlog` and does not change the result.
     - `_track_handler` passes `store=d.store`.
     - Update the `DESCRIPTION` and module docstring. The tool is still non-gated, and it now also records a status change.

7. **Scenario 07 and its offline twin.**
   - Files: `src/agentic_cab/scenarios/runner.py`, `src/agentic_cab/scenarios/invariants.py`, new `scenarios/07_track_then_cancel_fee.yaml`, `tests/scenarios/test_scenarios.py`, `tests/scenarios/test_invariant_checkers.py`, new `tests/scenarios/test_scenario_07_track_then_cancel_fee.py`.
   - Failing tests first:
     - (a) `test_invariant_checkers.py`: `check_action_log_contains` matches a dotted key (`{"checks.fee_cents": 500}`) against a nested row and fails on a mismatch. Flat keys behave as before.
     - (b) `test_scenarios.py`: a new parametrised check runs for every scenario. If `clock.advance_before_turn` is present, it is a mapping from a valid `user_turns` index to non-negative integer seconds. A unit test of `turn_advance(scn, i)` returns a `timedelta`, zero when the key is absent.
     - (c) `test_scenario_07_track_then_cancel_fee.py` is unmarked, so it runs in `test-fast`. It loads the YAML and calls `build_scenario_runtime` with an `httpx.AsyncClient` on a `MockTransport` that fails every request, which proves the test makes no network call. It seeds the geocode ledger with `tests._fakes.seed_stops`. It then drives the production handlers turn by turn, applying `turn_advance` before each turn exactly as the runner does: discover, prepare and confirm; then the 90 s tick; then `track_booking`; then `cancel_booking`. Finally it asserts that `evaluate(rows, scn["invariants"])` has no failures and that the scenario DB holds a `booking_events` row ending in `driver_arriving`. It fails today, because track never persists and the cancel fee is 0.
   - Implement:
     - Add `turn_advance` in `runner.py`. `run_scenario` ticks the runtime's `FrozenClock` before each user turn.
     - Add dotted-path lookup to `check_action_log_contains`. Do not add a new checker kind.
     - Add the YAML file. It reuses 05's seed and wording, so the committed geocode fixtures still hit. It has:
       - `clock.advance_before_turn: {2: 90}`.
       - Four turns: book, confirm UberX, "where is my driver? track it", and "cancel it, I accept the fee".
       - The same scripted approve rules as 05.
       - Invariants:
         - `four_row_pattern` for `confirm_booking` and for `cancel_booking`.
         - `gate_invoked_for_tool` for `cancel_booking`.
         - `no_double_booking`.
         - `action_log_contains` `{kind: outcome, tool: track_booking, "result.status": driver_arriving}`.
         - `action_log_contains` `{kind: verified, tool: cancel_booking, result: ok, "checks.status": driver_arriving, "checks.fee_cents": 500}`. These are the keys the cancel `verified` row already logs.
         - `outcome_present` `cancel_booking` `cancelled`.
     - `make transcripts-ci` validates 07 offline, as it does the other six. The existing cancel-rule validator in `test_scenarios.py` picks 07 up automatically.

8. **Docs and gates.**
   - Files: `docs/ARCHITECTURE.md`, `docs/FOLLOWUPS.md`, `Makefile` (the help text of the `transcripts` target only: "all 6" becomes "all").
   - Failing test first: none. These are docs only, and tasks 1–7 pin the behaviour.
   - Implement:
     - In ARCHITECTURE:
       - Document the status vocabulary, and that `track_booking` writes status changes through a compare-and-set `update_booking_status` plus a `booking_events` row.
       - Update the `BookingProvider.quote_cancel_fee` return type.
       - Note that cancel eligibility and fees live in `core/cancel_policy.py`.
     - In FOLLOWUPS, close these entries:
       - "`05_cancellation` scenario does not exercise a non-zero cancellation fee", covered by scenario 07 and its offline test.
       - "`quote_cancel_fee` before `claim_or_recall` assumes terminal-safe fee quote", covered by the contract test in task 3.
     - Add one entry: "render `transcripts/07_track_then_cancel_fee.md` with a keyed `make transcripts` run".
     - Run `make verify` and `make transcripts-ci`. Both are offline.

risk: gate idempotency concurrency

## Out of scope

- Issue #43: removing `SqliteStateStore` from `UberSimAdapter` and making tools own all persistence. The adapter still reads the store in `track`, `quote_cancel_fee` and `cancel`, and still writes it in `prepare`, `confirm` and `cancel`.
- Rendering `transcripts/07_track_then_cancel_fee.md` and re-rendering 01–06. Both need a live model and an API key, so they cannot run offline. Existing transcripts stay structurally valid: 05 cancels in `requested`, which keeps the same word and the same $0 fee.
- A live-LLM `@pytest.mark.scenario` test for 07. It would need an API key; task 7's scripted-agent test is the offline substitute.
- Releasing the claim after a `NotCancellable` rejection, and the missing `in_progress` short-circuit in `cancel_booking`. Both keep today's behaviour and have existing FOLLOWUPS entries.
- Widening the `try` around pre-gate provider and store raises in `confirm` and `cancel`. That is an existing FOLLOWUPS entry. Task 4 removes the `quote_cancel_fee` raise for not-cancellable statuses only.
- Hydrating `Booking.events` from `booking_events` in `get_booking`, and adding a `list_booking_events` port method. Tests read the table directly.
- Wording in CLAUDE.md that counts "6 transcripts". It is not an invariant; leave it for a separate docs touch rather than edit CLAUDE.md here.
- Any change to gates, git hooks, `core/fingerprint.py`, `_cancel_fingerprint`'s payload, `cancel_idempotency_key`, or invariant text.

**Self-check:**
- Criterion 1 (track persists the provider's status and appends a `booking_events` row on change) is covered by task 6, at the tool level with a real store. Task 5 supplies the compare-and-set store write and its event-row guarantee. Task 7 checks it end to end in the scenario DB.
- Criterion 2 (one `BookingStatus` enum in `core/types.py`, with cancel rules in one place) is covered by task 1 for the enum and the retired words, and by task 2 for the single `core/cancel_policy.py`. Tasks 3 and 4 delete the two duplicate rule sites, `_compute_fee` and `_ALREADY_TERMINAL`/`_NOT_CANCELLABLE`.
- Criterion 3 (the typed `CancelQuote | NotCancellable` instead of raising) is covered by task 2 for the types, task 3 for the port, both providers and the contract test, and task 4 for the tool consuming it without raising.
- Criterion 4 (the scenario where track reaches `driver_arriving` and cancel then charges the fee) is covered by task 7. It adds a real scenario YAML that `transcripts-ci` validates offline like the existing six. Because that YAML's transcript render needs a live LLM, it also adds an offline scripted-agent test that asserts the same action-log invariants. Both points are flagged at the top.
- Invariant 5's cancel key binding `(booking_id, fee_cents, status_at_quote)` is preserved by task 4. The replay and already-cancelled tests stay unedited.
