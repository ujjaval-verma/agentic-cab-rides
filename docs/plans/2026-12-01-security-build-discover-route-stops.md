# Plan: build discover route stops from geocoder output, not model tool args (#89)

## Goal

Make `discover_options` build each route stop (formatted text, lat, lng) only from results that `geocode_address` actually returned in this session. The model passes opaque geocode ids instead of address text and coordinates.

PR #92 (#28) already takes `formatted` from a fresh geocode of the model's text. These gaps remain:

- **Coordinates still come from the model.** [`discover.py`](../../src/agentic_cab/tools/discover.py) `_stop()` keeps the model's `lat`/`lng`, checked only to within 300 m. So the first criterion is not met.
- **The model's text drives a second lookup.** That text still decides which place `formatted` describes. A paraphrase misses the cache and sends a live Nominatim request, which breaks invariant 9 and fails offline ([FOLLOWUPS](../FOLLOWUPS.md), "`discover_options` can trigger a live geocode").
- **A mismatch gives no recovery hint.** It returns a bare `GeocodeMismatchError`.
- **The requested row still carries address text.** It holds `pickup_address`/`dropoff_address`, blanked only by the key-based redaction in [`action_log.py`](../../src/agentic_cab/adapters/action_log.py).

The fix adds a session-scoped `GeocodeLedger`:

- `geocode_address` records each result it returns under a ULID `geocode_id`.
- `DiscoverArgs` becomes `{pickup_geocode_id, dropoff_geocode_id, party_size}`.
- `discover_options` gets each stop from the ledger, makes no geocoder call, and does no tolerance check.
- An unknown id returns an error with a recovery hint.

## Acceptance criteria

- [ ] The route stops in `RideIntent` (formatted text and coordinates) come from geocoder output, not from model-supplied tool arguments, or the gate shows the geocoder's formatted text alongside the model's.
- [ ] A test shows that model-supplied address text that differs from the geocoder result cannot appear at the gate as the confirmed pickup or dropoff.
- [ ] The action log keeps to invariant 8: only `{formatted, lat, lng}` and no raw address text.

## Invariants touched

- **1 (layer direction):** `GeocodeLedger` is a plain in-memory class in `tools/`. It imports only `core` types. The agent still sees only tools, and `discover_options` loses its `GeocoderPort` dependency.
- **2 (structural gate):** `confirm_summary` and the channel path are unchanged. The gate keeps rendering from the fingerprinted option snapshot, whose route now carries geocoder coordinates too.
- **3 (fingerprint):** the derivation is unchanged. The snapshot route values now come from the ledger, so a tampered model value can't reach the snapshot at all.
- **5 (idempotency keys):** `intent_hash` still hashes pickup/dropoff `formatted`/lat/lng, now the geocoder's exact values instead of model-echoed floats. The derivation is unchanged, and keys are more stable across sessions. Scenario 06 (cross-session dedup) should be re-checked when transcripts are next rendered (#83).
- **7 (persistence split):** the ledger is per-session process memory, like the sim's option cache. It does not go into SQLite, and the geocode cache stays a flat-file cache.
- **8 (PII at log boundary):** the `discover_options` requested row no longer holds any address text, only ids and `party_size`. Outcome route stops stay `{formatted, lat, lng}` from the geocoder. The `geocode_address` outcome gains `geocode_id`, which is an opaque ULID. Unknown-id errors log the error type only.
- **9 (determinism):** `discover_options` makes no geocoder or network call, so a paraphrase can no longer trigger a live lookup.
- **11 (ULIDs):** add a `geocode_id` factory to `core/ids.py`.

## Tasks

1. **Ledger and id factory.**
   - Failing test first: new `tests/unit/test_geocode_ledger.py`.
     - `record(ref)` returns a canonical ULID.
     - `get(id)` returns that exact `AddressRef`.
     - An unknown id returns `None`.
     - Two records get distinct ids.
   - Then add `new_geocode_id()` to [`core/ids.py`](../../src/agentic_cab/core/ids.py) and a new `src/agentic_cab/tools/geocode_ledger.py` holding `GeocodeLedger` (pyright strict).

2. **`geocode_address` records results and returns `geocode_id`.**
   - Failing test first: extend `tests/unit/test_tool_geocode.py`.
     - The result has `geocode_id`, and `ledger.get(geocode_id)` equals the geocoder's ref.
     - The error path records nothing and returns no id.
     - The outcome row carries `geocode_id` and not the raw query.
   - Then change [`tools/geocode.py`](../../src/agentic_cab/tools/geocode.py): add the `ledger` kwarg, and add `geocode_id` to the result and to `DESCRIPTION`.

3. **`discover_options` takes geocode ids.**
   - Failing test first: rewrite `tests/unit/test_tool_discover.py`.
     - Seed the ledger with refs whose `formatted`/lat/lng are distinctive. Assert that the `RideIntent` the provider receives, captured by a spy provider, has exactly those values.
     - An unknown id returns `{"status": "error", "result": None, "error": "UnknownGeocodeId", "hint": "...call geocode_address for this stop and pass its geocode_id..."}`. The provider is not called, and the outcome row logs the type only.
     - Delete the two 300 m tolerance tests.
   - Then change [`tools/discover.py`](../../src/agentic_cab/tools/discover.py):
     - The new `DiscoverArgs` has the default `extra="ignore"`, so stray model keys are dropped. Don't forbid them: `run_turn` does not catch handler exceptions.
     - Add the `ledger` kwarg and drop `geocoder`.
     - Use each stop's ledger `AddressRef` as is.
     - Remove `GeocodeMismatchError`, `GEOCODE_MATCH_TOLERANCE_M` and `_distance_m`.
   - Land this in the same commit as task 7 so the suite stays green.

4. **Criterion 2: injected text cannot reach the gate.**
   - Failing test first: new `tests/unit/test_gate_route_from_geocoder.py`.
     - Use `StubGeocoder` to geocode "A" and "B" through the `geocode_address` handler from `build_handlers`.
     - Call the `discover_options` handler with the two ids plus injected keys (`pickup_address="Injected Plaza"`, `pickup_lat`/`pickup_lng` far away).
     - Then run `prepare_booking`, then `confirm_booking` with a capturing channel.
     - Assert the captured summary's `Pickup:`/`Dropoff:` lines show the geocoder's `formatted` and its coordinates to 5 decimal places. Assert "Injected Plaza" and the injected coordinates appear nowhere in the summary or the session JSONL.
   - Move `_CapturingChannel` from `tests/unit/test_tool_confirm.py` to [`tests/_fakes.py`](../../tests/_fakes.py) so both tests share it.

5. **Criterion 3: the action log keeps to invariant 8 end to end.**
   - Failing test first: update `tests/unit/test_discover_args_redaction.py`.
     - After a geocode → discover flow with raw street strings, the discover requested row's `args` keys are exactly `{pickup_geocode_id, dropoff_geocode_id, party_size}`.
     - The raw strings (and their URL-encoded forms) are absent from the JSONL.
     - Every route stop is exactly `{formatted, lat, lng}`.
     - Keep the `redact()` test for `pickup_address`/`dropoff_address`, since chat history from older sessions still holds those keys.
   - Fix whatever fails in `tools/discover.py` / `adapters/action_log.py`. Update the `_redact_route` docstring to say stops come from the session's geocode ledger.

6. **Wire the ledger into every composition root.**
   - Failing test first: add to `tests/unit/test_web_app_routes.py`. Two `build_handlers` calls for one session (the web rebuilds handlers on every POST /chat) share the ledger stored on that session's state. A `geocode_id` minted in turn 1 resolves in turn 2.
   - Add to `tests/unit/test_chat_repl.py`: the handler-dispatch test passes ids.
   - Then change:
     - [`agent/chat.py`](../../src/agentic_cab/agent/chat.py): `build_handlers(..., geocodes: GeocodeLedger)`, one ledger per REPL session, and the updated discover tool description.
     - [`web/app.py`](../../src/agentic_cab/web/app.py): a `geocodes` field on `_SessionState`, so it is evicted with the session.
     - [`scenarios/runner.py`](../../src/agentic_cab/scenarios/runner.py): one ledger per run.

7. **Move the remaining callers to ids.**
   - These tests start failing after task 3. Add a `seed_stops(ledger)` helper to `tests/_fakes.py` that records the default "A"/"B" refs and returns `DiscoverArgs`.
   - Update the direct callers in `tests/unit/`:
     - `test_tool_prepare.py`
     - `test_tool_confirm.py`
     - `test_tool_confirm_re_quote.py`
     - `test_tool_cancel.py`
     - `test_cancel_decline_releases_claim.py`
     - `test_cost_ledger.py`
     - `test_action_log_tool_field.py`
     - `test_web_app_routes.py`
   - Also update `tests/contract/test_restart_survival.py` and `tests/scenarios/test_repl_web_parity.py`.
   - In `tests/unit/test_cost_ledger_end_to_end.py`, the scripted client gains two `geocode_address` steps and reads `geocode_id` back from the tool results. Re-derive its expected microcent constants from the new step count.
   - Leave `test_chat_history_redaction.py` as is: it checks redaction of the old key shape.

8. **System prompt and docs.**
   - Failing test first: new `tests/unit/test_system_prompt.py`.
     - `SYSTEM_PROMPT` tells the model to pass `geocode_address`'s `geocode_id` to `discover_options`, never address text or coordinates.
     - On `UnknownGeocodeId`, the model should call `geocode_address` again.
     - The old "convert them to lat/lng first" wording is gone.
   - Then update:
     - [`agent/system_prompt.py`](../../src/agentic_cab/agent/system_prompt.py), including the tool-list line for `geocode_address`.
     - The invariant-8 audit row in [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md), which says stops come from the session geocode ledger.
     - [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md): remove the "can trigger a live geocode" item, which this fixes. Extend the #83 transcript item to note that committed transcripts show the old `discover_options` argument shape.
     - The stale `discover_options` reference in the docstring of [`adapters/geocoding/nominatim.py`](../../src/agentic_cab/adapters/geocoding/nominatim.py).

risk: idempotency

The confirm key's `intent_hash` inputs (pickup/dropoff lat/lng) now come from the ledger, not from the model. The derivation is unchanged, but the values differ from earlier runs.

## Out of scope

- **Re-rendering `transcripts/*.md`.** This needs live model calls (#83). It is only noted in FOLLOWUPS.
- **Removing the `formatted`-alias cache write** in `NominatimGeocoder.geocode`. It is now unused by discover but harmless. Only its docstring is fixed.
- **Rejecting low-confidence geocode ids in `discover_options`.** Asking the user to clarify an ambiguous address stays a system-prompt rule.
- **Persisting the ledger across process restarts.** After a restart the model gets `UnknownGeocodeId` with a hint and geocodes again. This is the same class of issue as the existing option-cache follow-up.
- **Checking that `intent_snapshot` agrees with the option route at confirm.** That is a separate existing FOLLOWUPS item.
- **The cancel summary's route rendering.** Separate FOLLOWUPS item.

Self-check: criterion 1 is covered by tasks 1–3 and 6, criterion 2 by task 4, and criterion 3 by tasks 2, 3 and 5. The issue comment's other points are covered too: the offline/paraphrase failure and the missing recovery hint by task 3, and the system-prompt guidance by task 8. Every task is offline, with no live model or network call.
