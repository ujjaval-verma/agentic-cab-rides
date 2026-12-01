# Plan: reject drafts whose intent snapshot disagrees with the fingerprinted route (#90)

## Goal

`confirm_booking` reads the non-fingerprinted `Draft.intent_snapshot` in two places: the re-quote (`provider.discover(draft.intent_snapshot)`) and `intent_hash`. The summary the human approves is built only from the fingerprinted `option_snapshot.details.route` ([`confirm.py`](../../src/agentic_cab/tools/confirm.py)). If someone edits the stored intent row, the confirm would re-quote and dedupe on a route the human never saw. This change makes `confirm_booking` check that the intent snapshot matches the fingerprinted route, field by field, and reject a mismatch. The check runs right after the fingerprint check: before the re-quote, the dedup lookup, the idempotency claim and the gate.

**Field coverage.** `RideRoute` ([`types.py`](../../src/agentic_cab/core/types.py)) has `pickup` and `dropoff` (`RouteStop{formatted, lat, lng}`), `when` and `party_size`. That is every field the criterion names, so all of them are compared directly against the route. No other fingerprinted field is needed, and the fingerprint algorithm does not change. The provider copies these values straight from the intent (`_route_from_intent` in [`provider.py`](../../src/agentic_cab/adapters/uber_sim/provider.py)), and both snapshots go through the same pydantic JSON round-trip in the store. So the comparison uses exact equality:

- `str ==` for `formatted`
- `float ==` for `lat` and `lng`
- `==` for `when` (`"now"` never equals a datetime)
- `int ==` for `party_size`

A tolerance would leave room to slip a different route through. `vehicle_class` already comes from the fingerprinted `option_snapshot.details` in `intent_hash`, so it needs no check.

## Acceptance criteria

- [ ] `confirm_booking` compares `intent_snapshot` pickup and dropoff (formatted, lat, lng), party size and `when` with `option_snapshot.details.route`, and rejects a mismatch before the idempotency claim and before the gate.
- [ ] The rejection emits `requested` → `verified` (rejected) → `outcome`, with no `executed` row.
- [ ] A test changes the stored intent row and asserts the rejection, that the channel is never called and that no claim row exists.

## Invariants touched

- **2 (gate structurally enforced):** the rejection returns before `channel.request`, so a mismatched draft never reaches the human. Nothing changes in how the gate works.
- **3 (fingerprint before gated call):** `fingerprint()` and the `_validate_draft` check stay as they are. The new check runs after the fingerprint matches, so it only ever compares against a route the fingerprint already vouches for.
- **4 (re-quote before confirm):** the re-quote still runs on every draft that passes. The check runs before it, so `provider.discover` is never called with an intent that doesn't match the route.
- **5 (idempotency keys):** `intent_hash` and `confirm_idempotency_key` in [`ids.py`](../../src/agentic_cab/core/ids.py) are not edited. Any draft that passes the check has identical intent and route values, so its key is the same as before. The rejection happens before `claim_or_recall`, so it leaves no claim row and needs no `release_claim`.
- **6 (four-row log):** the rejection goes through the existing `_emit_verified(..., "rejected", reason)` and `_emit_outcome("rejected", ...)`, which gives `requested` → `verified` (rejected) → `outcome` with no `executed` row.
- **8 (PII at the log boundary):** the `verified` row records only the names of the fields that differ (for example `"dropoff.lat"`). It never records their values, and no `raw` text is logged.

## Tasks

1. **Pure comparison helper.**
   - Failing test first, in [`tests/unit/test_tool_confirm.py`](../../tests/unit/test_tool_confirm.py): `test_intent_route_mismatches_*`.
     - A matching `RideIntent` and `RideRoute` returns `[]`. Include both a `"now"` case and a datetime `when` case.
     - Parametrize over `pickup.formatted`, `pickup.lat`, `pickup.lng`, `dropoff.formatted`, `dropoff.lat`, `dropoff.lng`, `party_size` and `when`: changing one field returns exactly that field name.
     - Changing only `raw`, `confidence` or `vehicle_class_preference` returns `[]`, because those fields are neither in the route nor in the hash.
   - Then implement `_intent_route_mismatches(intent: RideIntent, route: RideRoute) -> list[str]` in [`src/agentic_cab/tools/confirm.py`](../../src/agentic_cab/tools/confirm.py). It must stay pyright-strict clean.

2. **Reject a tampered stored intent row before the re-quote, claim and gate.**
   - Failing test first, in [`tests/unit/test_tool_confirm.py`](../../tests/unit/test_tool_confirm.py): `test_tampered_intent_row_rejected_before_claim_and_gate`.
     - Parametrize over the same 8 fields.
     - Set up with `_prepare(...)`. Then edit the row directly: `UPDATE drafts SET intent_snapshot = json_set(intent_snapshot, '$.<path>', <value>)`, with `'$.when'` set to an ISO datetime string and `'$.party_size'` set to 3. This follows the existing `test_fingerprint_mismatch_short_circuits` pattern.
     - Run `confirm_booking` with a `CapturingChannel` and `patch.object(sim, "discover", wraps=...)`.
     - Assert:
       - `status == "rejected"` and `reason == "intent_route_mismatch"`
       - the row kinds are exactly `["requested", "verified", "outcome"]`
       - `verified.result == "rejected"`, and `verified.checks` has `intent_route_match: False` plus the mismatched field name
       - `ch.captured == []`
       - discover was called 0 times
       - `SELECT COUNT(*) FROM idempotency_keys` is 0, and so is the count from `bookings`
   - Then call the helper in `confirm_booking` immediately after the `_validate_draft` block and before step 3. It runs only when `intent_snapshot` is a `RideIntent` and `option_snapshot.details` is a `RideOptionDetails` with a non-None `route`. Every other shape falls through to the existing 3a guards unchanged, so the `option_route_missing` and `intent_snapshot_missing_or_unsupported` behaviour and tests stay the same.

3. **Update the test whose premise this change removes.**
   - `test_confirm_summary_reads_only_the_fingerprinted_snapshot` in [`tests/unit/test_tool_confirm.py`](../../tests/unit/test_tool_confirm.py) builds a mismatched draft and expects it to reach the gate. After Task 2 that test fails, which is correct.
   - Rewrite it as `test_forged_intent_draft_never_reaches_gate`. It keeps the `put_draft` forgery, which covers the in-memory construction path, and asserts the rejection with `ch.captured == []`.
   - The rule that the summary renders only from the snapshot stays covered by `test_confirm_summary_golden` and `test_confirm_request_summary_shows_route_time_party_and_price` (`summary == confirm_summary(draft.option_snapshot)`).

4. **Regression check that idempotency, dedup and in-progress behaviour are unchanged. No code edits.**
   - Run the existing tests first and confirm they stay green:
     - `test_retry_after_synthetic_failure_reuses_idempotency_key`, which pins the key derived from `intent_hash` plus `confirm_idempotency_key`
     - [`tests/unit/test_confirm_dedup.py`](../../tests/unit/test_confirm_dedup.py)
     - [`tests/unit/test_tool_confirm_in_progress.py`](../../tests/unit/test_tool_confirm_in_progress.py), whose stub intent already matches its stub route
     - [`tests/unit/test_tool_confirm_re_quote.py`](../../tests/unit/test_tool_confirm_re_quote.py)
     - [`tests/contract/test_restart_survival.py`](../../tests/contract/test_restart_survival.py)
   - `git diff` must show no change to [`src/agentic_cab/core/ids.py`](../../src/agentic_cab/core/ids.py) or [`src/agentic_cab/core/fingerprint.py`](../../src/agentic_cab/core/fingerprint.py).
   - Finish with `make verify`. It runs offline: no scenario marker, no model or network call.

5. **Docs.** No failing test here; this is documentation only.
   - In [`src/agentic_cab/tools/confirm.py`](../../src/agentic_cab/tools/confirm.py), add step "2a. Intent/route agreement" to the module docstring.
   - In [`docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md), add step 2a to "Core flow: `confirm_booking`". Also extend the `Draft` data-model sentence: "`intent_snapshot` is not fingerprinted; confirm rejects it unless it equals the route, then it feeds re-quote and the intent hash."
   - Remove the item "`confirm_booking` does not check that `intent_snapshot` agrees with `option_snapshot.details.route`" from [`docs/FOLLOWUPS.md`](../../docs/FOLLOWUPS.md).
   - Invariant wording in `CLAUDE.md` is untouched.

risk: gate idempotency fingerprint

## Out of scope

- Changing `intent_hash`, `confirm_idempotency_key` or the fingerprint algorithm (invariant 5 and the technical note).
- Deriving the re-quote intent or the hash from the route instead of from `intent_snapshot`. This plan only rejects drafts where the two disagree.
- Moving the existing `option_route_missing` and `intent_snapshot_missing_or_unsupported` guards ahead of the re-quote. Their order stays as it is.
- Appointment intents, which are an existing FOLLOWUPS item. The check only runs for ride drafts.
- Comparing `vehicle_class_preference`, `raw`, `confidence` or `provider_metadata`. They are neither in the route nor in the hash.
- Cancel-path drafts and keys.

Self-check: Tasks 1 and 2 cover criterion 1 (field-by-field comparison, rejected before the claim and the gate). Task 2 covers criterion 2 (asserts the `requested` → `verified` (rejected) → `outcome` rows with no `executed` row) and criterion 3 (edits the stored intent row in SQL; asserts the rejection, that the channel is never called and that no `idempotency_keys` row exists). Task 4 shows the key derivation is unchanged. Every task runs offline.
