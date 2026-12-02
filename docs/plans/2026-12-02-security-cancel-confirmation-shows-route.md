# Plan: #91, cancel confirmation shows route, time and party from the booking snapshot

> **Scope check:** The plan has 7 tasks. It needs no gate, hook or invariant change. The cancel gate fingerprint and the cancel idempotency key stay as they are: both are still bound to `(booking_id, fee_cents, status_at_quote)`. Only the content of `ConfirmationRequest.summary` and one docstring change.
>
> **Offline feasibility:** The whole plan runs offline. `make transcripts-ci` runs `render-transcripts --dry-run --assert-invariants`, which only checks the structure of `scenarios/*.yaml`. It makes no LLM call and no provider call. No transcript re-render is needed: no committed transcript contains the cancel summary text.

## Goal

Today [`cancel_booking`](../../src/agentic_cab/tools/cancel.py) prompts `Cancel {title}? Fee: ${amount_cents / 100:.2f} {currency}`. That has two problems:

- The human cannot tell which ride they are cancelling.
- The fee is formatted with float division, which goes against invariant 10.

The fix renders the cancel summary from the stored booking snapshot (`booking.summary`, the fingerprinted option copied at confirm time). It uses the same labelled-line style as `confirm_summary` in [`confirm.py`](../../src/agentic_cab/tools/confirm.py) and integer-only money formatting.

The target format:

```
Cancel {title}?
Pickup: {formatted} ({lat:.5f}, {lng:.5f})
Dropoff: {formatted} ({lat:.5f}, {lng:.5f})
Pickup time: now | YYYY-MM-DD HH:MM UTC
Party size: N
Fee: $X.YY CUR
```

If the snapshot has no route (a legacy booking with `route=None`, or non-ride details), the four route lines are replaced by one line, `Route: unavailable`, and the human is still prompted.

I chose to prompt safely rather than reject before the gate. Rejecting would leave a real booking that the user could never cancel. Cancelling only ever reduces exposure, and the human still sees the title and fee and has to approve. The `Cancel {title}?` header keeps the existing `Cancel UberX` prefix, so scripted rules keep matching.

## Acceptance criteria

- [ ] The cancel `ConfirmationRequest.summary` shows pickup, dropoff, pickup time and party size from `booking.summary.details.route`, plus the fee, as labelled lines in the same style as the confirm summary.
- [ ] The fee is formatted with integer arithmetic only.
- [ ] A cancel for a booking whose snapshot has no route still prompts safely (a clear "route unavailable" line) or is rejected before the gate. Tests cover both the route and no-route cases.
- [ ] The scripted cancel rules in the scenarios still match, and `make transcripts-ci` passes.

## Invariants touched

- **1 Layering.** The formatting helpers move into a tool-layer module, `src/agentic_cab/tools/summary_format.py`, which both `confirm.py` and `cancel.py` import. There are no upward edges, and channels still only display `req.summary`.
- **2 Structural gate.** Every non-replay cancel still goes through `ConfirmationChannel.request`, including the no-route case. The recall path (step 3) is untouched and still does not re-prompt. Decline still calls `release_claim`.
- **3 Fingerprint.** No change to `core/fingerprint.py` or `_cancel_fingerprint`. The `_cancel_fingerprint` docstring says it "covers exactly what the user sees". It is reworded: the route lines come from the immutable stored booking snapshot named by `booking_id`, which the fingerprint already binds. The payload is not changed.
- **5 Idempotency.** `cancel_idempotency_key` and its inputs are unchanged, so no key changes.
- **6 Four rows.** No new rejection path is added. The no-route case goes through the normal gate, so the rows are still `requested → verified → executed → outcome`.
- **8 PII.** The summary reads only `RouteStop` `{formatted, lat, lng}`, never `raw`. The summary is not written to the action log; `verified` logs the `ConfirmationResult` only.
- **9 Determinism.** The summary is a pure function of the stored snapshot and the quoted fee. It reads no clock and uses no RNG.
- **10 Money.** The fee is rendered as `cents // 100` and `cents % 100:02d`. No float appears in source or tests.
- **13 / 14.** No TODOs and no `print()`. The FOLLOWUPS entry is closed rather than moved.

## Tasks

1. **Shared summary helpers (pure refactor).**
   - Files: new `src/agentic_cab/tools/summary_format.py`, `src/agentic_cab/tools/confirm.py`, new `tests/unit/test_summary_format.py`.
   - Failing test first: `test_summary_format.py` imports `one_line`, `stop_line`, `when_text` and `money_text` from the new module and asserts the following.
     - `money_text(Money(5, "USD")) == "$0.05 USD"`, `1505 → "$15.05 USD"`, `100000 → "$1000.00 USD"`.
     - The currency goes through `one_line`.
     - `one_line("a\nb c") == "a b c"`.
     - `when_text("now") == "now"`, and an aware datetime renders as `YYYY-MM-DD HH:MM UTC`.
   - Implement: move `_one_line`, `_breaks_line`, `_stop_line`, `_when_text` and `_price_text` (renamed `money_text`) into the new module. `confirm.py` imports them. `confirm_summary` stays exported from `confirm.py`, because `tests/scenarios/test_scenarios.py` imports it there. The existing confirm golden and injection tests in `tests/unit/test_tool_confirm.py` must stay green without edits.

2. **`cancel_summary` with a route.**
   - Files: `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_cancel.py`.
   - Failing test first: `test_cancel_summary_golden_with_route` calls a public `cancel_summary(option, fee)` on a fixed `Option`. The option has `RideOptionDetails(route=RideRoute(...))`, `when="now"`, `party_size=2`, and `Money(1505, "USD")`. The test asserts the exact six-line string above, ending in `Fee: $15.05 USD`. A second case uses a datetime `when` and checks the `Pickup time:` line.
   - Implement: `cancel_summary(option: Option, fee: Money) -> str`, built only from `option` and `fee` using the shared helpers. Export it in `__all__`.

3. **No-route and injection safety.**
   - Files: `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_cancel.py`.
   - Failing tests first:
     - (a) `RideOptionDetails(route=None)` gives `Cancel {title}?`, `Route: unavailable`, then `Fee: …`, with no `Pickup:` line.
     - (b) `AppointmentOptionDetails` gives the same `Route: unavailable` output.
     - (c) A title or `formatted` value that contains `\nFee: $0.00 USD` or `\nPickup: Evil` cannot produce an extra line that starts with a label. Assert that the line count is fixed and that only one line starts with each label.
   - Implement the `route is None` / non-ride branch in `cancel_summary`. Every interpolated string goes through `one_line`.

4. **Wire it into the gate, end to end.**
   - Files: `src/agentic_cab/tools/cancel.py`, `tests/unit/test_tool_cancel.py`.
   - Failing tests first, using the existing `CapturingChannel` pattern:
     - (a) A booking made through `_book` (the sim fills in the route) produces a summary equal to `cancel_summary(booking.summary, fee)` that contains `Pickup:`, `Dropoff:`, `Pickup time:`, `Party size:` and `Fee: $0.00 USD`.
     - (b) No-route case: `store.put_booking(booking.model_copy(...))` with `details.route=None`. The gate is called once, the summary contains `Route: unavailable`, the result is `cancelled`, and the rows are `requested, verified, executed, outcome`.
     - Rewrite `test_cancel_fee_in_gate_summary` so the expected fee string is built with integer arithmetic (`f"${c // 100}.{c % 100:02d}"`) instead of `/ 100`.
   - Implement: `summary=cancel_summary(booking.summary, fee)` at step 5. Remove the float expression.

5. **Scenario cancel rule still matches.**
   - Files: `scenarios/05_cancellation.yaml`, `tests/scenarios/test_scenarios.py`.
   - Failing test first: `test_scenario_cancel_rules_match_cancel_summary` runs offline in `test-fast`.
     - For every scenario approve or decline rule whose match includes `Cancel`, the rule matches `cancel_summary(_uberx_option_with_route(), Money(0, "USD"))`.
     - In 05, the rule just before the cancel rule (the `Confirm UberX` list rule) does not match that summary. Rules are first-match-wins, so this proves the cancel is not approved by the confirm rule.
   - Implement: change the 05 rule to `match: ["Cancel UberX", "Pickup:", "Dropoff:", "Pickup time:", "Party size:", "Fee:"]`. The test fails until this change is made, if it also asserts that the labels are present. The existing string rule in `tests/unit/test_scripted_channel.py` stays as it is, because it tests string semantics.

6. **Docs.**
   - Files: [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md), [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md), `src/agentic_cab/tools/cancel.py` (the `_cancel_fingerprint` docstring).
   - Failing test first: none. These are docs only, and tasks 2–5 already pin the behaviour.
   - Implement:
     - Extend the `cancel_booking` paragraph in ARCHITECTURE: the summary is rendered from the stored `booking.summary` route plus the integer-formatted fee, and shows `Route: unavailable` when there is no route.
     - Remove or tick the FOLLOWUPS entry "The cancel confirmation summary shows only title and fee".
     - Reword the fingerprint docstring as described under invariant 3.

7. **Gates.**
   - Files: none new.
   - Run `make verify` (fmt-check, lint, pyright strict on `core/` and `tools/`, test-fast) and `make transcripts-ci`, both offline.
   - Fix anything the helper move breaks, such as imports of private `_one_line` from `confirm.py` in tests, by pointing them at `summary_format`. Do not weaken any assertion.

risk: gate

## Out of scope

- Any change to `_cancel_fingerprint`'s payload, `cancel_idempotency_key`, the confirm flow, hooks, or CLAUDE.md invariant text.
- Rejecting route-less bookings before the gate. The plan prompts safely instead, as explained in Goal.
- The missing `in_progress` short-circuit in `cancel_booking` (a separate FOLLOWUPS entry).
- A pre-existing issue: in scenarios 01–04 and 06, the confirm rule `["UberX", "Pickup:", …]` would also match the new cancel summary if the agent ever cancelled there. The old string rule `"UberX"` already matched the old summary, and those scenarios do not cancel. Tightening those rules (for example, to `"Confirm UberX"`) can be a follow-up.
- Re-rendering `transcripts/*.md` (`make transcripts`), which needs a live model.
- Formatting negative money amounts.

**Self-check:**
- Criterion 1 (labelled route lines plus fee, from `booking.summary.details.route`) is covered by tasks 1, 2 and 4.
- Criterion 2 (integer-only fee) is covered by task 1 (`money_text`), task 2 (golden `$15.05`) and task 4 (float removed from code and test).
- Criterion 3 (safe prompt with no route, tests for both cases) is covered by task 3 (unit level) and task 4 (end to end, route and no-route).
- Criterion 4 (scenario cancel rules match, `transcripts-ci`) is covered by tasks 5 and 7.
