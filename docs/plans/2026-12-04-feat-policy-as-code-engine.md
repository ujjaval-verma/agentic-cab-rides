# Plan: policy-as-code engine evaluated before the human gate (#54)

> **Scope check:** 8 tasks. No git-hook, `CLAUDE.md` invariant or SQL schema change is needed. Decisions the issue leaves open:
>
> - **`escalate` means "ask the human, and show why".** The normal confirmation prompt ends with an extra policy line, and nothing is auto-approved. #58 later replaces this with a supervisor queue.
> - **Cancels are never blocked by policy.** All five rules limit new rides, and blocking a cancel would leave the user with a ride they cannot get out of. Cancels still go through `PolicyPort`, and their `verified` rows still carry the policy identity.
> - **The rendered transcript cannot be produced offline.** The repo has no recorded model calls (#32), and `make transcripts-ci` checks only that each scenario YAML has its required fields (#85). The evidence is an offline test that drives the real tool handlers, as scenario 07 does.
> - **The pinned fingerprint digest changes.** Task 1 adds a field to the fingerprinted option. Drafts open during the upgrade fail the fingerprint check and must be prepared again; they live for 3 minutes.

## Goal

Versioned YAML rules decide whether a ride may be put to a human at all. Every `verified` row says which policy was in force.

## Acceptance criteria

- `PolicyPort` evaluated after re-quote and before the confirmation channel; returns `allow | deny(reason) | escalate(reason)`.
- YAML policy supports: per-ride spend cap, daily spend cap, allowed time window, geofence, surge-multiplier cap.
- Every `verified` row records `policy_id`, `policy_version`, and the policy content hash; deny short-circuits (no `executed` row).
- Scenario: a ride over the cap is denied without invoking the channel.

## Design decisions

**Order in `run_gated`:** claim or recall → existing rejection → `in_progress` → **policy** → channel → post-approval check → **policy again** → provider.

- **Replays skip policy.** The original approval stands (invariant 2). Otherwise a booking could be denied by the daily spend it caused itself.
- **Policy runs again after approval.** Two prompts can be open at once, each under the daily cap alone but over it together. The action proceeds only if the second result is `allow` or is identical to the one the human saw.
- **Errors fail closed.** If evaluation raises, there is no prompt and no provider call, and the claim is released.

**Inputs:** price, surge and stops come from the fingerprinted option that the human sees and the provider receives. A re-quote that moves the price by more than the threshold has already returned `price_changed`.

**Reasons:** a fixed enum of codes, such as `over_ride_cap`. The policy receives coordinates but no address text, so a reason cannot contain any.

**Identity versus decision:** `policy_id`, `policy_version` and `policy_hash` are top-level fields on every `verified` row. `checks.policy` (`decision`, `reasons`) appears only when policy was evaluated. Early rejections and replays have the identity only.

## Invariants touched

- **1 Layering.** The port is in `core/ports.py` and the YAML adapter in `adapters/policy/`. Only `composition.py` constructs it. Tools read the day's spend from the store and pass it in, so the adapter never sees a `StateStore`.
- **2 Gate.** `run_gated` keeps the only `channel.request` call. Policy can stop a prompt but can never approve.
- **3 Fingerprint.** The surge multiplier joins the fingerprinted snapshot. The check itself is unchanged.
- **4 Re-quote.** Policy runs after confirm's re-quote, which is unchanged.
- **5 Idempotency.** Key derivation is unchanged. A denial releases the claim through the existing path, so a later retry is evaluated afresh.
- **6 Action log.** Row kinds and order are unchanged. A denial logs `requested`, `verified(rejected)`, `outcome`.
- **7 Persistence.** Daily spend is read from existing SQLite tables. The policy is a committed file.
- **8 PII.** Only reason codes are logged or shown.
- **9 Determinism.** "Now" and "today" come from the injected `Clock`.
- **10 Money.** Caps are integer cents. The surge multiplier is a `Decimal`.

## Tasks

Each task is one commit and leaves `make verify` green.

### 1. Put the surge multiplier on ride options

**Files:** `src/agentic_cab/core/types.py`, `src/agentic_cab/adapters/uber_sim/provider.py`, `tests/unit/test_uber_sim_provider_wiring.py`, `tests/unit/test_fingerprint.py`

**Failing tests first:**
- `discover` at peak returns options with `surge_multiplier == Decimal("3.0")`, and `Decimal("1")` with no surge curve.
- Changing the multiplier changes the fingerprint.

**Implement:** add `surge_multiplier: Decimal | None = None` to `RideOptionDetails`, set it in `UberSimAdapter.discover`, and update the pinned digest with a comment, as was done for `route`.

### 2. Add `PolicyPort` and the YAML engine

**Files:** `src/agentic_cab/core/ports.py`, new `src/agentic_cab/adapters/policy/{__init__.py,yaml_policy.py,default.yaml}`, new `tests/unit/test_yaml_policy.py`

**Failing tests first:**
- Each rule has an allowed case, a boundary case and a violation.
- `on_violation: escalate` returns escalate. Any deny outranks an escalate, and every reason for the winning result is returned.
- A missing surge multiplier under a surge cap is a violation. A ride in another currency is denied.
- A cancel is allowed by a policy that denies every ride.
- Editing a cap changes the hash even if `version` does not change.
- Unknown keys fail at load, and so does an unquoted `22:00`, which YAML reads as the integer 1320.

**Implement:**
- **Port:** `ref` (`policy_id`, `version`, `content_hash`) and `evaluate(request) -> PolicyDecision`. Ride and cancel requests are separate types, so a ride cannot be mistaken for a cancel. The pickup time must be timezone-aware.
- **Rules:** each is optional and has `on_violation: deny | escalate`, default `deny`.
  - **Time window:** quoted `"HH:MM"` in UTC, and may wrap midnight.
  - **Geofence:** a latitude/longitude box that must contain both stops.
- **Hash:** the existing `fingerprint()` of the parsed policy, so comments and whitespace do not affect it.
- **`default.yaml`:** $500 per ride, $1,000 per day, 4.0x surge. It sets no time window or geofence, so existing flows behave as before.

### 3. Read the day's booked spend

**Files:** `src/agentic_cab/core/ports.py`, `src/agentic_cab/adapters/state_store.py`, `tests/unit/test_state_store.py`, and test store stubs if pyright requires the method

**Failing test first:** `booked_cents_since(since, currency)` sums active and completed bookings. It excludes cancelled and failed ones, earlier days and other currencies. Use dates far from the real date.

**Implement:** join `bookings` to `drafts` and date each booking by `consumed_at`, falling back to the draft's `created_at`. Do not use `bookings.created_at`: it is written from the wall clock (existing FOLLOWUPS entry) and would be wrong under `FrozenClock`.

### 4. Wire the policy in and stamp every `verified` row

**Files:** `src/agentic_cab/tools/{gated,confirm,cancel,catalog}.py`, `src/agentic_cab/composition.py`, `src/agentic_cab/web/app.py`, `tests/_fakes.py`, `tests/unit/test_gated.py`, `tests/unit/test_import_boundaries.py`, and the tests that call `confirm_booking`, `cancel_booking` or `build_handlers` directly

**Failing tests first:** the three policy fields are on the `verified` row for:
- **Confirm:** approved, declined, unknown draft, `price_changed`, `duplicate_intent`, replayed and `in_progress`.
- **Cancel:** approved, unknown booking and already cancelled.

**Implement:**
- `ActionRecorder` takes the policy's `ref` and adds it in `verified()`, so no call site can omit it.
- `policy` is a required argument everywhere. A permissive default would let missing wiring skip policy silently. About 16 test files need a mechanical edit to pass an allow-all fake from `tests/_fakes.py`.
- `build_web_dependencies` loads the policy first, so a bad file stops startup before anything is opened.
- Add the YAML adapter to the "constructed only in `composition.py`" boundary test.

### 5. Evaluate before the gate, and deny

**Files:** `src/agentic_cab/tools/{gated,confirm,cancel}.py`, `tests/unit/test_gated.py`, `tests/unit/test_tool_confirm.py`, `tests/unit/test_tool_cancel.py`

**Failing tests first:**
- A denied ride returns `rejected` with its reason code, with no prompt, `executed` row or provider call. The same draft succeeds once the policy allows it.
- A `price_changed` confirm is never evaluated.
- Replaying a booked ride returns it even when the policy would now deny it.
- If evaluation raises, there is no prompt and the key can be claimed again.
- A cancel under a deny-every-ride policy still prompts and completes.

**Implement:** `GatedAction` gains a required function that builds the policy request, so each evaluation reads current spend. `run_gated` calls the policy just before `channel.request`, and a denial uses the existing `_reject` path.

### 6. Escalate, and check again after approval

**Files:** `src/agentic_cab/tools/gated.py`, `tests/unit/test_gated.py`, `tests/unit/test_tool_confirm.py`

**Failing tests first:**
- An escalated ride prompts, and the summary ends with a `Policy:` line naming every reason. Approving books it; declining does not.
- Two rides are open at the gate, each under the daily cap but over it together. Both are approved, the first books, and the second is rejected without a provider call.
- A ride that was allowed when prompted but escalates after approval is rejected, because the human never saw that reason.

**Implement:** append the line to a copy of the `ConfirmationRequest`, using fixed text per code. Evaluate again after the existing post-approval check, immediately before `verified(ok)`.

### 7. Scenario: a ride over the cap is denied

**Files:** new `scenarios/08_policy_denies_over_cap.yaml`, `src/agentic_cab/composition.py`, new `tests/scenarios/test_scenario_08_policy_denies_over_cap.py`

**Failing test first:** load the scenario YAML, build the runtime with `build_scenario_runtime`, and drive discover, prepare and confirm through the production handlers with no network. Replace the channel's `request` with one that fails the test if called. Then evaluate the scenario's own invariants.

**Implement:**
- An optional inline `policy:` mapping in scenario YAML. Other scenarios use the default policy.
- A $3.00 per-ride cap. The test's UberX route costs about $4.20.
- An approve rule in the script, which existing scenario checks require. If the gate were wrongly reached, the ride would book and the invariants would fail.
- Invariants from existing checkers: `verified` is rejected with `checks.policy.decision: deny` and `checks.confirmation: null`, the provider confirm count is 0, and the outcome is `rejected`.

### 8. Docs and final gates

**Files:** `docs/ARCHITECTURE.md`, `docs/FOLLOWUPS.md`, module docstrings in `confirm.py`, `cancel.py` and `gated.py`

**Failing test first:** none; docs only.

- **ARCHITECTURE:** add the port, the new `run_gated` order, the `verified` row fields, the YAML format, and what escalate and cancel mean. Add policy denial to the claim table. Note that the gate summary can now end with a policy line.
- **FOLLOWUPS:** add the scenario 08 transcript render, which needs live model calls, and the remaining daily-cap race described below.
- **Run** `make verify`, `make transcripts-ci` and the scenario 07 and 08 offline tests.

`risk:` gate idempotency concurrency fingerprint

## Out of scope

- A persisted escalation queue, supervisor approval and timeouts (#58).
- Closing the daily-cap race fully. Two confirms whose provider calls overlap, for example in separate processes, can still exceed the cap together. A fix needs spend reserved in the database.
- Per-user daily caps. Bookings have no owner, so the cap covers the whole instance.
- Counting cancellation fees as spend; they are not persisted yet (#110).
- Local time zones, non-rectangular geofences, and choosing a policy file by environment variable.
- Recorded model calls (#32) and evaluating invariants in `make transcripts-ci` (#85).
