# Plan: #43, tools own persistence; adapters receive no state store

> **Scope check:** 7 tasks. No git-hook, `CLAUDE.md` or gate-rule change is needed. Two points to know before starting:
>
> - **The `BookingProvider` port changes.** `confirm`, `track`, `quote_cancel_fee` and `cancel` take the `Draft` or `Booking` object instead of an id. Without a store, an adapter cannot look up a draft or booking created before a restart or in another web session. In-memory caches would break both cases.
> - **An appointment cannot reach `confirmed` in this issue.** `confirm_booking` rejects non-ride drafts before the gate, and `discover_options` only builds a `RideIntent`. Lifting either is #45, which is blocked by this issue. The new contract test runs all three steps for both providers. The ride must end `confirmed`. The appointment must get past "unknown draft" and end in today's typed rejection, `intent_snapshot_missing_or_unsupported`. Its discover step calls `provider.discover` directly.

## Goal

Tools become the only code that reads or writes drafts and bookings. Adapters take domain objects in and return domain objects. Any provider's draft can then be found by `confirm_booking`, whether or not the adapter knows about SQLite.

## Acceptance criteria

- `prepare` tool persists the draft; `confirm` tool persists the booking; no adapter imports or receives a `StateStore`.
- A tool-level contract test runs discover → prepare → confirm against every registered provider.
- Existing scenarios pass unchanged.

## Invariants touched

- **1 Layering.** Removes the adapter-to-adapter import of `SqliteStateStore`. Tools use the `StateStore` port. A new AST test enforces this.
- **2 Gate.** `ConfirmationChannel` calls, their order, summaries and `release_claim` on decline are unchanged.
- **3 Fingerprint.** `confirm_booking` passes the provider the same `Draft` object it verified. Today the adapter re-reads the row after the gate, so this closes a gap. `core/fingerprint.py` is untouched.
- **4 Re-quote.** The replacement draft made on `price_changed` must now be saved by `confirm_booking`, or its `new_draft_id` would be unknown on the next call.
- **5 Idempotency.** Key derivation, `claim_or_recall` and `finalize_idempotency` are unchanged. `confirm` and `cancel` still require `idempotency_key`. The booking is saved before the key is finalized, so a recall always finds it.
- **6 Action log.** Row kinds and order are unchanged.
- **7 Persistence split.** Same tables, no schema change. Only the caller of the write moves.
- **9 Determinism.** No new clock or RNG reads.

## Tasks

Each task is one commit and leaves `make verify` green.

### 1. `quote_cancel_fee` and `cancel` take a `Booking`

**Source files:** `src/agentic_cab/core/ports.py`, `src/agentic_cab/adapters/uber_sim/provider.py`, `src/agentic_cab/adapters/mock_appointment/provider.py`, `src/agentic_cab/tools/cancel.py`

**Failing test first** (`tests/unit/test_uber_sim.py`): an adapter over an empty store quotes and cancels a `Booking` it has never seen, and writes no row.

**Implement:**
- Both adapters use the passed booking. `UberSimAdapter.cancel` stops writing. The mock keeps its `_idempotency` dict.
- After approval, `cancel_booking` **re-reads the booking from the store**, re-quotes that copy, and passes the same copy to `provider.cancel`. Reusing the pre-gate booking would hide a status change made while the gate was open. `test_cancel_quote_change_during_gate_aborts_before_provider` guards this.
- Move the tool's `put_booking` to directly after `provider.cancel`, before the `executed` row. The adapter's write happens at that point today. Add a test where the log raises on `executed` and the stored status is still `cancelled`.

**Tests to update:**
- `tests/unit/test_tool_cancel.py`: two direct `sim.quote_cancel_fee` calls and `spy_cancel`.
- `tests/unit/test_uber_sim.py`: quote and cancel tests. Remove `test_quote_cancel_fee_unknown_booking_still_raises`; `test_cancel_unknown_booking` covers the case at the tool.
- `tests/unit/test_mock_appointment_provider.py` and `tests/contract/test_booking_provider_contract.py`: pass the returned booking along.
- Stub providers in `tests/unit/test_tool_track.py`, `test_action_log_tool_field.py` and `test_readonly_tools_use_clock.py`.

### 2. `track` takes a `Booking`

**Source files:** `src/agentic_cab/core/ports.py`, both providers, `src/agentic_cab/tools/track.py`

**Failing test first** (`tests/unit/test_tool_track.py`): for a booking missing from the store, `track_booking` returns the error `unknown booking: <id>`, logs `requested` + `outcome`, and never calls the provider. This replaces `test_track_booking_absent_from_store_returns_result_writes_nothing`.

**Implement:** the tool loads the booking and passes it on. The error text matches what the Uber adapter raises today. The `ValueError` handler stays for provider errors.

**Tests to update:**
- `tests/unit/test_tool_track.py`: the happy-path, two-row and runner-kwargs tests use an empty store, so seed the booking (`_real_store` needs a booking id parameter). Update the expected text in `test_unknown_booking_returns_error_dict_no_raise`.
- `tests/unit/test_action_log_tool_field.py`: seed a draft and booking for the track test.
- `tests/unit/test_readonly_tools_use_clock.py`: `_StubStore.get_booking` returns its booking.
- `tests/unit/test_uber_sim_provider_wiring.py` and the contract suite: direct `track` calls.
- The same three stub providers as task 1.

### 3. `confirm` takes a `Draft`; the confirm tool saves the booking

**Source files:** `src/agentic_cab/core/ports.py`, both providers, `src/agentic_cab/tools/confirm.py`

**Failing test first** (`tests/unit/test_uber_sim.py`): `sim.confirm(draft, idempotency_key=...)` returns a booking and the store has no row for it.

**Implement:**
- Adapters use the passed draft and write nothing. The mock drops `_draft_cache` and `_bookings`.
- `confirm_booking` calls `store.put_booking(booking)` directly after `provider.confirm`, inside the existing `try`. That is before the `executed` row, `consume_draft`, `finalize_idempotency` and `set_booking_intent_hash`. Add the same log-failure test as task 1.

**Tests to update:**
- Direct `confirm` calls: `test_uber_sim.py`, `test_uber_sim_provider_wiring.py`, `test_mock_appointment_provider.py`, `test_tool_catalog.py` (all in `tests/unit/`) and the contract suite.
- `tests/unit/test_tool_catalog.py`: `test_track_handler_persists_through_session_store` must now save the booking itself.
- `tests/contract/test_restart_survival.py`: `_spy_confirm` signature.
- `tests/contract/test_booking_provider_contract.py`: remove `test_draft_expiry_honored`, since an unknown id can no longer be passed. Task 6 replaces it at the tool level.
- Stub provider signatures, as in task 1.

### 4. The prepare tool saves the draft

**Source files:** `src/agentic_cab/tools/prepare.py`, `src/agentic_cab/tools/confirm.py`, `src/agentic_cab/tools/catalog.py`, `src/agentic_cab/adapters/uber_sim/provider.py`

**Failing tests first:**
- `tests/unit/test_tool_prepare.py`: `prepare_booking(..., store=store)` with `MockAppointmentProvider` leaves the draft in the store.
- `tests/unit/test_uber_sim.py`: `sim.prepare` alone writes no draft.
- `tests/unit/test_tool_confirm_re_quote.py`: after `price_changed`, `store.get_draft(new_draft_id)` is found, and confirming that draft does not return "unknown draft". This pins the second `provider.prepare` call, inside `confirm_booking`.

**Implement:**
- `prepare_booking` gains a required `store: StateStore` and calls `put_draft` before its `outcome` row. `_prepare_handler` passes `store=d.store`.
- The re-quote branch in `confirm_booking` calls `store.put_draft(new_draft)` before logging.
- Remove the adapter's `put_draft` in the same commit. `put_draft` is a plain `INSERT`, so two writers would fail on the primary key.

**Direct `prepare_booking` callers that need `store=`:**
- `tests/contract/test_restart_survival.py`
- `tests/scenarios/test_repl_web_parity.py`
- `tests/unit/`: `test_action_log_tool_field.py`, `test_cancel_decline_releases_claim.py`, `test_cost_ledger.py`, `test_tool_cancel.py`, `test_tool_confirm.py`, `test_tool_confirm_re_quote.py`, `test_tool_prepare.py`, `test_web_app_routes.py`
- The helpers `_prepare` (`test_tool_confirm.py`, `test_cost_ledger.py`) and `_discover_prepare` (`test_tool_confirm_re_quote.py`) need a store parameter.

**Tests that call `sim.prepare` and then rely on the stored draft:** `_prepare_draft` in `tests/unit/test_confirm_dedup.py`, and `tests/unit/test_tool_catalog.py`. Both must call `store.put_draft`.

### 5. Remove the store from `UberSimAdapter`

**Source files:** `src/agentic_cab/adapters/uber_sim/provider.py`, `src/agentic_cab/composition.py`, `src/agentic_cab/web/app.py`

**Failing test first** (`tests/unit/test_import_boundaries.py`): an AST check over `adapters/**/*.py`, except `state_store.py`. No module may import `agentic_cab.adapters.state_store` or use the names `StateStore` or `SqliteStateStore`, including in annotations.

**Implement:** drop the import, the `store` parameter and `_store`.

**Production callers:**
- `composition.py`: `build_repl_runtime`, `build_scenario_runtime`, and `new_web_session_adapters`, which loses its own `store` parameter.
- `web/app.py::_create_session` calls `new_web_session_adapters`. It keeps `store` for `WebConfirmationChannel`.

**Tests that construct `UberSimAdapter(store=...)` (25 sites, 19 files):**
- `tests/contract/`: `conftest.py`, `test_booking_provider_contract.py`, `test_restart_survival.py` (2)
- `tests/scenarios/`: `test_repl_web_parity.py`
- `tests/unit/`: `test_action_log_tool_field.py`, `test_cancel_decline_releases_claim.py`, `test_chat_repl.py`, `test_confirm_dedup.py`, `test_cost_ledger.py`, `test_discover_args_redaction.py`, `test_gate_route_from_geocoder.py`, `test_tool_cancel.py` (2), `test_tool_catalog.py` (2), `test_tool_confirm.py`, `test_tool_confirm_re_quote.py`, `test_tool_discover.py`, `test_tool_prepare.py`, `test_uber_sim.py` (2), `test_uber_sim_provider_wiring.py` (3)

`tests/unit/test_composition.py` also calls `new_web_session_adapters(store=...)` twice. Delete any store fixture left unused.

### 6. Tool-level contract test

**Files:** new `tests/contract/test_tool_flow_contract.py`, `tests/contract/conftest.py`

**Test first:** parametrised through the existing `provider_fixture`, which is today's list of registered providers. It uses a real `SqliteStateStore` and a channel that records requests.
- **Discover:** `discover_options` for ride providers; `provider.discover(intent)` for the rest.
- **Prepare:** `prepare_booking`. The stored draft's recomputed fingerprint equals `draft.fingerprint`.
- **Confirm:** `confirm_booking`. For every provider, the `verified` row has `draft_found` and `fingerprint_match` true.
- **Expected end state, in a per-provider table:**
  - `uber_sim`: `confirmed`, four rows, booking in the store.
  - `mock_appointment`: `rejected` with `intent_snapshot_missing_or_unsupported`, no gate request, no `executed` row. #45 changes this entry.
- **Unknown draft:** for every provider, an unknown `draft_id` is rejected with "unknown draft" and `provider.confirm` is not called.

To see it fail for the original reason, temporarily remove the `put_draft` call in `prepare_booking`.

### 7. Docs and final gates

**Files:** `docs/ARCHITECTURE.md`, `docs/FOLLOWUPS.md`, and stale docstrings in the touched modules

**Failing test first:** none; docs only.

- **ARCHITECTURE:** update the `BookingProvider` port row, the invariant 1 audit row, and the `confirm_booking`, cancel and track flow text.
- **FOLLOWUPS:**
  - Delete the entry about `UberSimAdapter.__init__` typing its store as `SqliteStateStore`.
  - Correct the `UberSimAdapter.confirm()` idempotency entry, which cites the adapter's `put_booking` upsert.
  - Correct the `MockAppointmentProvider.prepare()` entry: the gap is now pinned by task 6 and tracked in #45.
- **Run** `make verify` and `make transcripts-ci`.
- **Scenario evidence:** `git diff` shows no change under `scenarios/` or `transcripts/`. `test_scenario_07_track_then_cancel_fee.py` passes unedited; it drives the production handlers offline. `transcripts-ci` only validates scenario YAML, and the live-model scenario tests need an API key. Offline cover for 04 is the re-quote test in task 4. For 06 it is `test_confirm_dedup.py` and `test_restart_survival.py`.

`risk:` gate idempotency concurrency fingerprint

## Out of scope

- Appointment bookings reaching `confirmed`, appointment intent hashing, and a non-ride `discover_options` (#45).
- `UberSimAdapter._booking_created_at` staying in memory (#107).
- Test-only fields on `UberSimAdapter` (#47) and the adapter registry (#49).
- Persisting the adapter's option and intent caches.
- Making the writes after `provider.confirm` atomic (existing FOLLOWUPS entry).
- `WebConfirmationChannel` receiving a `StateStore`. It lives in `web/`, not `adapters/`, and stores pending confirmations.
- Any edit to scenario YAML, transcripts, `CLAUDE.md`, hooks, the schema or key derivation.

## Self-check

- **Criterion 1:** the prepare tool saves the draft (task 4), the confirm tool saves the booking (task 3), and no adapter imports or receives a store (tasks 1–5, enforced by the AST test in task 5).
- **Criterion 2:** task 6 runs all three steps for both providers, with the appointment limits stated at the top.
- **Criterion 3:** task 7 checks it. Scenario files and scenario assertions do not change; `test_repl_web_parity.py` changes only its constructor and `prepare_booking` arguments.
