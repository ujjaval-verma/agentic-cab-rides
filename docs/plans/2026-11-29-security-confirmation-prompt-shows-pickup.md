# Plan: #27, confirmation prompt shows pickup, dropoff, time, party size and price

> **Offline feasibility:** You can run the whole plan offline with no API key. `make transcripts-ci` runs `render-transcripts --dry-run --assert-invariants`. That command only checks that each `scenarios/*.yaml` has its required top-level keys. It makes no LLM call, no provider call and replays no fixture. The repo has no recorded LLM or provider fixtures. `fixtures/geocode/*.json` are geocoder inputs and do not change. The one syrupy snapshot (`tests/unit/__snapshots__/test_render_transcript.ambr`) renders from rows built by hand inside the test, so this change does not affect it. The only test that needs a live model is `tests/scenarios/test_scenario_06_cross_session_dedup.py` (`@pytest.mark.scenario`). It is not part of `make verify` / `make test-fast` or `make transcripts-ci`, and it stays green after a live re-render because its scripted rule matches labels the code emits. `tests/scenarios/test_repl_web_parity.py` drives the tools directly with no LLM and runs in `test-fast`.

## Goal

Today the human approves on `Confirm {title} for $X?` (`_summary` in `src/agentic_cab/tools/confirm.py`). That text has no route in it, and the route is not in the fingerprint at all.

- `Draft.fingerprint` is `sha256(canonical_json(option_snapshot))`.
- Pickup, dropoff, `when` and party size live only in `Draft.intent_snapshot`, which is not fingerprinted.
- `RideOptionDetails` carries only `vehicle_class` and `capacity`.

The fix:

1. Copy the route into the fingerprinted option snapshot. Add a new `RideOptionDetails.route`, filled in by `UberSimAdapter.discover`. The fingerprint now covers it.
2. Build `ConfirmationRequest.summary` only from `draft.option_snapshot`, never from `intent_snapshot`, `ConfirmArgs` or the `prepare_booking` result. The summary has a fixed set of labelled lines: pickup, dropoff, pickup time, party size, price.
3. Show it on both the CLI and web channels.
4. Fail closed when a ride snapshot has no route.

## Acceptance criteria

- `ConfirmationRequest.summary` (CLI and web) includes formatted pickup, dropoff, pickup time, party size, and price.
- The displayed fields are derived from the fingerprinted snapshot, not from model-authored text.
- Scenario rules and snapshot tests updated (including any pinned digest re-pin the snapshot change needs); `make transcripts-ci` passes.

## Invariants touched

- **1 Layering.** The formatter lives in the tool layer (`tools/confirm.py`). Channels only display `req.summary`. The new types go in `core/types.py`. No upward edges.
- **2 Structural gate.** Every confirm still goes through `ConfirmationChannel.request`. Only the content of the summary changes. The idempotency replay path (`_handle_claim_shortcircuit`) is untouched and still does not re-prompt. The CLI still reads from `tty_path`.
- **3 Fingerprint.** The algorithm in `core/fingerprint.py` does not change. Because the route is now part of `Option`, a route changed between prepare and confirm gives a fingerprint mismatch. The pinned digest in `tests/unit/test_fingerprint.py` is re-pinned, which criterion 3 allows. Stored drafts created before the upgrade will fail the fingerprint check: their dump now includes `"route": null`. Drafts live for 3 minutes, so this is acceptable and will be noted in the PR.
- **4 Re-quote.** No change. The re-quoted option comes from `discover(intent_snapshot)`, so the new draft carries the same route.
- **5 Idempotency.** `intent_hash` and the key derivation are untouched. They still read `intent_snapshot`, so no idempotency key changes.
- **6 Four rows.** The new "route missing" rejection emits `verified` `rejected` followed by `outcome`. No `executed` row is written, and the claim is never taken.
- **8 PII.** `RouteStop` holds only `{formatted, lat, lng}`, with no `raw`. This is exactly the shape the invariant allows in logs. The discover `outcome` row therefore carries no raw address text.
- **9 Determinism.** The route is copied from the intent. No clock reads and no RNG.
- **10 Money.** Price is formatted from `amount_cents` at the render boundary.
- **14 No `print()`.** The CLI keeps writing through `sys.stderr.write`.

## Tasks

1. **Route types in the fingerprinted snapshot.**
   - Files: `src/agentic_cab/core/types.py`, `tests/unit/test_fingerprint.py`, `tests/unit/test_types.py`.
   - Failing test first:
     - `test_fingerprint_changes_on_route_mutation`: swapping the dropoff in `details.route` changes the digest.
     - `test_ride_route_has_no_raw_field`: `RouteStop` rejects or omits `raw`.
     - `test_fingerprint_pinned_digest` will fail once the field exists. Re-pin `_OPT_PINNED_DIGEST` to the new value and add a one-line comment on why, as the existing docstring asks.
   - Implement:
     - Frozen `RouteStop(formatted: str, lat: float, lng: float)`.
     - Frozen `RideRoute(pickup: RouteStop, dropoff: RouteStop, when: Literal["now"] | datetime, party_size: int)`.
     - `RideOptionDetails.route: RideRoute | None = None`. The default keeps the existing construction sites valid, and stored `Booking.summary` rows still load.

2. **The provider fills in the route.**
   - Files: `src/agentic_cab/adapters/uber_sim/provider.py`, `tests/unit/test_uber_sim.py`, plus one action-log test (`tests/unit/test_tool_discover*.py` or a new `tests/unit/test_discover_route_redaction.py`).
   - Failing test first:
     - Every option `discover(intent)` returns has `details.route` equal to the intent's pickup/dropoff `formatted`/`lat`/`lng`, `when` and `party_size`.
     - `prepare` gives `fingerprint == fingerprint(option)` including the route.
     - The discover `outcome` row in the JSONL log contains no `raw` key.
   - Implement: build `RideRoute` from the `RideIntent` in `discover`.

3. **Summary built from the snapshot.**
   - Files: `src/agentic_cab/tools/confirm.py`, `tests/unit/test_tool_confirm.py`, `docs/ARCHITECTURE.md`.
   - Failing tests first, using the existing `CapturingChannel` pattern:
     - (a) A golden exact-string summary test for a fixed option. This is the new "snapshot test".
     - (b) The summary contains the pickup and dropoff labels and coordinates, pickup time, party size and `$X.YY USD`.
     - (c) Snapshot-only proof: put in the store a draft whose `intent_snapshot` dropoff differs from `option_snapshot.details.route.dropoff`, with a valid fingerprint over the option. The summary shows the route value and never the intent value.
     - (d) Injection: a `formatted` or `title` containing `\nDropoff: Evil` cannot produce a second line that starts with a label.
   - Implement a public `confirm_summary(option: Option) -> str`. `_summary(draft)` delegates to it.
   - Format:
     - Header line: `Confirm {title}?`, which keeps the existing `Confirm UberX` prefix.
     - Fixed labelled lines: `Pickup: {formatted} ({lat:.5f}, {lng:.5f})`, `Dropoff: …`, `Pickup time: now` or `YYYY-MM-DD HH:MM UTC`, `Party size: N`, `Price: $X.YY CUR`.
     - Every interpolated string goes through a `_one_line()` helper. It replaces newlines and other Unicode control characters (category `C*`) with a space.
     - Coordinates are shown because they are what the provider prices and routes on, so a misleading label next to other coordinates is visible.
   - Update the `Draft` / core-flow step 7 text in `docs/ARCHITECTURE.md`: the summary is derived from `option_snapshot`, and `RideOptionDetails.route` exists.

4. **Fail closed when the route is missing.**
   - Files: `src/agentic_cab/tools/confirm.py`, `tests/unit/test_tool_confirm.py`, `tests/unit/test_tool_confirm_in_progress.py`.
   - Failing test first: a ride draft with `route=None`, a valid fingerprint and a `RideIntent` returns `rejected` / `option_route_missing`. The channel is never called. Rows are `requested`, `verified` (rejected), `outcome`, with no `executed`.
   - Implement the check next to the existing step-3b `RideOptionDetails` guard in `_compute_intent_context`. That is before the claim, so no `release_claim` is needed and idempotency is unaffected.
   - Update the `_opt()` fixture in `test_tool_confirm_in_progress.py` to include a route, so it still reaches the `in_progress` short-circuit.

5. **CLI and web display.**
   - Files: `src/agentic_cab/adapters/confirmation/cli.py`, `tests/unit/test_cli_confirmation.py`, `tests/unit/test_web_confirmation_channel.py`.
   - Failing test first:
     - CLI: with stderr captured and a multi-line summary, every summary line is written indented, and the fingerprint line still follows. The existing tty-not-stdin tests stay as they are.
     - Web: the published `pending_confirmation` event's `summary` equals `req.summary` exactly, newlines included.
   - Implement: the CLI indents each line of `req.summary`. The web side needs no code change: `web/channel.py` and `web/app.py` pass `req.summary` through unchanged, and `app.js` sets `textContent` under `.modal .summary { white-space: pre-wrap }`. The test pins that behaviour.

6. **Scenario rules match the route labels.**
   - Files: `src/agentic_cab/adapters/confirmation/scripted.py`, `tests/unit/test_scripted_channel.py`, `scenarios/01…06_*.yaml`, `tests/scenarios/test_scenarios.py`, `tests/scenarios/test_repl_web_parity.py`.
   - Failing tests first:
     - `test_scripted_channel.py`: a rule whose `match` is a list approves only when every substring is present. A string `match` behaves exactly as before.
     - `test_scenarios.py`: every scenario has an approve rule whose list `match` includes `Pickup:`, `Dropoff:`, `Pickup time:` and `Party size:`. That rule matches `confirm_summary(...)` for a synthetic UberX option with a route. This runs offline in `test-fast`.
   - Implement:
     - List support in `ScriptedConfirmationChannel`.
     - Change each confirm rule to `match: [<existing title token>, "Pickup:", "Dropoff:", "Pickup time:", "Party size:"]`. For 01–04 and 06 the token is `"UberX"`; for 05 it is `"Confirm UberX"`.
     - 05's `"Cancel UberX"` rule stays a string. The cancel summary is unchanged.
     - Update `_CONFIRM_SCRIPT` in `test_repl_web_parity.py` the same way.
   - The labels come from code, so the rules still match after a live re-render in #83.

7. **Gates.**
   - Files: none new. Optionally add a `docs/FOLLOWUPS.md` entry (see Out of scope).
   - Run `make verify` (fmt-check, lint, pyright strict on `core/` and `tools/`, test-fast) and `make transcripts-ci`, both offline.
   - Fix any exact-shape assertions on discover output that the new `route` key breaks (for example in `test_uber_sim.py` or the web route tests). Do not weaken them.

`risk: gate fingerprint`

## Out of scope

- **No `make transcripts` and no transcript re-render.** Re-rendering `transcripts/*.md` needs a live model and an API key, so it moves to #83 (maintainer). Nothing in this plan needs network access or a key.
- No change to the fingerprint algorithm, the idempotency key derivation, `intent_hash`, hooks, or any CLAUDE.md invariant text.
- Cancel confirmation summary (`tools/cancel.py`): it still shows title and fee. Showing the route there is a follow-up.
- A check that `intent_snapshot` agrees with `option_snapshot.details.route` at confirm. Re-quote and the intent hash still read the non-fingerprinted intent. This is a follow-up for `docs/FOLLOWUPS.md`.
- Resolving `when: "now"` to a concrete clock time in the snapshot.
- Any change to the `prepare_booking` result the model sees.

**Self-check:**
- Criterion 1 (summary fields on CLI and web) is covered by tasks 3 and 5.
- Criterion 2 (fields come from the fingerprinted snapshot) is covered by tasks 1–4: the route goes into the snapshot, the provider fills it in, the summary reads only `option_snapshot`, and a snapshot without a route fails closed.
- Criterion 3 (rules, snapshot tests, digest re-pin, `transcripts-ci`) is covered by tasks 1, 3, 6 and 7.
