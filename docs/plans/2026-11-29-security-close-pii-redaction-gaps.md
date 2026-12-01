# Plan: close PII redaction gaps in the action log and chat history (#28)

## Goal

Invariant 8 says raw address text never reaches persisted logs, and phone numbers and names go through `redact()`. Today it holds only partly:

- **Action log.** [`src/agentic_cab/tools/discover.py`](../../src/agentic_cab/tools/discover.py) sets `AddressRef.formatted = args.pickup_address` / `args.dropoff_address`, which is model-supplied text, not geocoder output. Because the log boundary can't tell the two apart, `_redact_route` in [`src/agentic_cab/adapters/action_log.py`](../../src/agentic_cab/adapters/action_log.py) blanks every route stop, and any other logged `AddressRef` keeps raw text through `_redact_address`.
- **Error strings.** [`src/agentic_cab/tools/geocode.py`](../../src/agentic_cab/tools/geocode.py) logs `"error": str(exc)`. An HTTP error message carries the request URL, including the URL-encoded raw query, which gets past every redaction rule.
- **Chat history.** [`src/agentic_cab/agent/chat.py`](../../src/agentic_cab/agent/chat.py) and [`src/agentic_cab/scenarios/runner.py`](../../src/agentic_cab/scenarios/runner.py) write it verbatim, without `redact()`.

The fix:

- `discover_options` gets `formatted` from the geocoder.
- The log keeps that geocoder text plus lat/lng.
- Error strings carry only the exception type.
- Both chat-history writers go through `redact()` with name detection turned on.

Other tools were checked and don't leak: `prepare_booking`, `confirm_booking`, `cancel_booking`, `track_booking` and `list_active_bookings`. The `summary_title` field that some of them log is already covered.

## Acceptance criteria (verbatim)

- Action-log rows carry only geocoder-formatted addresses + lat/lng; a test feeds a raw address and asserts it is absent from the JSONL.
- Chat history passes through `redact()` for phone numbers and names before persistence.
- `make transcripts-ci` passes.

## Invariants touched

- **1. Layer direction.** `discover_options` (Tools) gains a `geocoder: GeocoderPort` argument. That is a port, so no edge points upward. Only the composition roots call the new chat-history adapter.
- **3. Fingerprint.** The algorithm is unchanged. The `formatted` value inside `option_snapshot` becomes geocoder text, and prepare and confirm both hash the same snapshot.
- **5. Idempotency.** `intent_hash` hashes `pickup/dropoff.formatted`, which is now geocoder output and more stable. Derivation is unchanged. Keys stored before this change won't match new ones; the PR calls this out.
- **7. Persistence split.** Chat history stays JSONL.
- **8. PII redaction.** This is the invariant being fixed. Its wording doesn't change.
- **9. Determinism.** Discover geocodes through `GeocodeCache`. A formatted-string alias in the cache keeps the second lookup offline and deterministic.

## Tasks

For each task, write the failing test first and see it fail, then implement.

1. **Raw-address absence test (criterion 1).**
   - Files: `tests/unit/test_discover_args_redaction.py`, and a new `tests/unit/_fakes.py` with `StubGeocoder`. The stub returns `formatted=f"Geocoded #{n}, Testville"`.
   - Failing test `test_discover_log_carries_geocoder_formatted_not_raw` asserts:
     - neither raw address appears anywhere in the JSONL;
     - each route stop in the `outcome` row is exactly `{formatted: <stub>, lat, lng}`;
     - the `requested` row's `args.pickup_address` is `"[redacted-address]"`.
2. **`discover_options` takes `formatted` from the geocoder.**
   - Files: `tools/discover.py`, `adapters/geocoding/nominatim.py`, and the call sites in `agent/chat.py` and `scenarios/runner.py`.
   - `discover_options` takes a required keyword argument `geocoder: GeocoderPort`. It geocodes pickup and dropoff, and builds each `AddressRef` with `raw` set to the arg, `formatted` from the geocoder, and lat/lng from the args.
   - If the geocoder raises, it logs an error `outcome` with `error=type(exc).__name__`, does not call the provider, and never uses `str(exc)`.
   - `NominatimGeocoder.geocode` also caches each result under `result.formatted`.
   - Tests:
     - Task 1's test.
     - `test_discover_geocoder_error_logs_type_only`.
     - A nominatim test: `geocode(result.formatted)` makes no HTTP call.
3. **Let geocoder text through the log boundary.**
   - Files: `adapters/action_log.py`, `tests/unit/test_action_log.py`.
   - `_redact_route` keeps `formatted`, `lat` and `lng` for each stop and drops every other key. Its docstring explains why this is safe now.
   - Failing test: rewrite the existing route test. Stops with extra keys such as `raw` and `note` come out as exactly `{formatted, lat, lng}`.
4. **`geocode_address` error leak.**
   - File: `tools/geocode.py`.
   - Set `"error": type(exc).__name__` in both the logged row and the returned payload.
   - Failing test `test_geocode_error_does_not_leak_query`: an exception message holding the URL-encoded query. Assert neither the encoded nor the plain form appears in the JSONL.
5. **Update the other callers.**
   - Add `geocoder=StubGeocoder()` at every existing test call of `discover_options`, in `tests/unit`, `tests/contract` and `tests/scenarios`.
   - Where a test asserts on `formatted`, expect the stub's value.
   - No new test: the `TypeError` that Task 2 causes in these tests goes green again.
6. **Chat-history redaction test (criterion 2).**
   - File: new `tests/unit/test_chat_history_redaction.py`.
   - Failing test `test_write_chat_history_redacts_phone_and_names`. The history contains:
     - user text with a name and a phone number;
     - an assistant text block plus a `tool_use` with `pickup_address`;
     - a `tool_result` JSON string with a phone number.
   - It asserts:
     - the raw name, phone numbers and address are absent from the file;
     - `[redacted-name]` and `[redacted-phone]` are present;
     - each line still parses as JSON;
     - `role`, `type`, `id`, `name` and lat values are unchanged;
     - the in-memory history is not mutated.
   - Second test `test_repl_turn_persists_redacted_chat` follows the pattern of `test_chat_repl.py`.
7. **Name detection in `redact()` and a shared chat-history writer.**
   - Files: `adapters/action_log.py`, new `adapters/chat_history.py`, `agent/chat.py`, `scenarios/runner.py`.
   - `redact(payload, *, names: bool = False)` passes `names` down every recursive call. With `names=True`, a string leaf gets `_NAME`, then `_PHONE`.
   - The action log keeps the default, so its behaviour is unchanged.
   - `write_chat_history(path, history)` writes one `json.dumps(redact(m, names=True), default=str)` line per message.
   - Both write sites call it. Neither changes the history that goes back to the model.
8. **Docs and follow-ups.**
   - `docs/ARCHITECTURE.md`: in the invariant 8 audit row, add `write_chat_history` and the geocoder-sourced `formatted`.
   - `docs/FOLLOWUPS.md`:
     - A raw address typed into free-text user prose can't be found by regex, so it stays in chat history. This is a known limit.
     - Re-rendered transcripts will show the new redaction (#83).

risk: fingerprint idempotency. The algorithms are unchanged, but the `formatted` input to the fingerprint and to `intent_hash` changes from model text to geocoder output.

## Out of scope

- Re-rendering the markdown transcripts, which needs a live model (#83).
- Fixing the `transcripts-ci` dry-run (#85).
- Detecting addresses in free-text prose.
- Any change to gates, hooks, or the wording of invariant 8.
- Persisting web-app chat history, which is in memory only today.

Self-check: Tasks 1–5 cover criterion 1 (the absence test, geocoder-formatted stops, and the closed error leaks). Tasks 6–7 cover criterion 2 (the persisted-chat test and `redact(..., names=True)` at both write sites). Criterion 3 is the `make transcripts-ci` gate run. It must stay green, but it is not evidence of behaviour; the pytest tests are.
