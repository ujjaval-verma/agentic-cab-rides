# Writeup — Marketplace Swap & Production Failure Modes

## 1. Swapping marketplaces

**Lyft (trivial).** Same `RideIntent`, same `Option.details` shape. A new
`LyftAdapter` implementing `BookingProvider` passes the same contract suite
at `tests/contract/test_booking_provider_contract.py`. Agent, tools,
confirmation gate, action log, fingerprint logic: unchanged. Estimate: ~1
day, mostly auth/SDK plumbing.

**Zocdoc (the abstraction's stress test).** Zocdoc is not a cab service —
it books healthcare appointments. The architecture survives because of
three deliberate choices:

1. **`Intent` is a tagged union.** Add `AppointmentIntent` alongside
   `RideIntent`.
2. **`Option.details` is a discriminated union.** Add
   `AppointmentOptionDetails` (provider, slot, location, in-person /
   telehealth, specialty).
3. **`BookingProvider.supported_intent_kinds: set[str]`** routes intents
   to capable adapters.

The remaining additions: one intent-router rule in the agent's tool-call
resolution, and a new tool surface variant (`reschedule_appointment`
replaces `cancel_booking` semantics — Zocdoc rescheduling is the
dominant flow). The tool layer's fingerprint logic, the
`ConfirmationChannel` design, the four-row action log, and the SQLite
idempotency table are unchanged.

**This claim is tested, not just prose.**
`tests/contract/test_booking_provider_contract.py` runs a parametrized
suite over `UberSimAdapter` (ride intent) and `MockAppointmentProvider`
(appointment intent). Both adapters pass the same Protocol-level contract
tests — idempotency, option rejection, cancel no-op, fingerprint
stability — without any test reaching into adapter-specific shape. The
suite is the swap proof: the abstraction holds for a second, structurally
different intent kind.

## 2. What breaks first in production

**Cross-session idempotency.** Hardened. The confirm key is now bound to a
hash of the user's stable intent (pickup, dropoff, 10-minute-bucketed `when`,
party size, vehicle class) rather than the per-session `draft_id`, with a
generation counter (incremented when prior bookings for the same intent reach
a terminal status — legitimate re-bookings) and an agent-supplied
`intent_override_nonce` for the explicit "yes, book another" path. The key
survives `draft_id` regeneration and process restart; an active duplicate
intent surfaces as `outcome.status="duplicate_intent"` carrying the existing
booking ID, and the agent must obtain explicit user confirmation before
retrying with a nonce. See `docs/ARCHITECTURE.md` § "Core flow:
`confirm_booking`" for the algorithm, and scenario `06_cross_session_dedup`
for the proof.

**Price drift quote ↔ confirm.** Mitigated. `confirm_booking` re-quotes
via `provider.discover()` after the fingerprint check and before invoking
the gate. If drift exceeds `RE_QUOTE_DRIFT_THRESHOLD_CENTS`, the tool
returns `PriceChanged` with a new draft — the gate is never invoked at
a stale price. The `04_surge_on_confirm` scenario drives this path
deterministically.

**Agent ↔ reality state drift.** Not mitigated. The agent's mental model
of "current ride" can diverge from the provider's view (the driver
cancels, the ride starts, ETAs change). Production needs a background
polling loop refreshing `bookings.status` and surfacing transitions to
the agent's context. Today the agent only learns about state changes
when it asks.

**Provider option durability — REPL/web parity assumed.** Not yet
mitigated. This project assumes production needs both surfaces (REPL +
web) to be first-class — see
[`docs/ARCHITECTURE.md`](ARCHITECTURE.md#runtime-topology) for the
current process model on each. The REPL is a single long-lived process so the
provider's in-memory `_option_cache`/`_intent_cache` survive naturally
across turns; the web app instantiates a fresh adapter per `POST /chat`
and previously lost the cache between `discover_options` and
`prepare_booking` — surfacing as `unknown option_id` on the second turn.
PR #8 memoizes the `UberSimAdapter` per `session_id`, which closes the
within-process gap, but the caches still vanish on restart. Production
fix: persist options to SQLite (mirroring how drafts and bookings
already persist) so `prepare()` re-hydrates from disk on a cache miss
(`docs/FOLLOWUPS.md`).

**Credential management.** Not mitigated. `ANTHROPIC_API_KEY` lives in a
chmod-600 `.env` outside the repo — fine for one laptop, but no rotation
audit, no per-user scoping, no broadcast on rotate. Production direction: a
secret-manager loader at process start (1Password CLI / Bitwarden CLI for
local dev; AWS or GCP Secrets Manager with IAM-scoped reads for deploys).
Full sketch + concrete commands in [`docs/FOLLOWUPS.md`](FOLLOWUPS.md).

**Agent-level determinism is partial.** `claude-opus-4-7` is an
extended-thinking model and rejects the `temperature` parameter, so the
agent runs at the model's default sampling. Provider, store, log, and
clock layers are bit-deterministic via `FrozenClock` + seeded RNG; the
agent's *reasoning prose* is not. Scenario invariants are written against
action-log structure (which is deterministic), not against chat content
(which can drift). Production fix: route scenario runs through a
non-thinking model (e.g. Sonnet) with `temperature=0`, or assert only on
the structured layers — the current contract suite already does the
latter. CLAUDE.md invariant 9 documents this caveat explicitly.

Other landmines, one-line: payment auth scope is assumed (Uber-style
pre-auth) — production needs SCA. Per-provider rate limits aren't
implemented — without a token bucket and backoff, agent retries
multiply load. Action-log retention/rotation is unbounded — production
needs windows and (for compliance) signed append-only storage. Freeform
agent prose is not redacted today; only structured fields are.

## 3. What I'd build next, in priority order

1. **Background `track_booking` polling loop** — closes agent ↔ reality
   state drift.
2. **Webhook / Slack `ConfirmationChannel`** — proves the third channel
   works after CLI + web; closes the abstraction.
3. **Real `LyftAdapter`** — empirical proof the contract holds against a
   second real provider, not just a second mock.
4. **VCR-style record/replay for Anthropic SDK calls** — cassettes under
   `fixtures/llm/`, mirroring the existing `fixtures/geocode/` pattern, so
   scenario tests run in CI without an API key. Cuts cost without cutting
   the behavioural coverage that today only runs on the developer's
   laptop. See [`docs/FOLLOWUPS.md`](FOLLOWUPS.md).
5. **Payment authorization flow** — pre-confirm scope grant.

## 4. The cost ledger

**What it is.** Every Anthropic call the agent loop makes is priced and
recorded on a per-session `CostMeter` (`agent/loop.py` records it before
branching on `stop_reason`, so a turn's final call is captured too). The
meter is only a buffer. The action log is the durable record: the meter is
drained into log rows, and the log is the ledger.

**Units and prices.** Cost is integer microcents (1 cent = 1,000,000
microcents), never a float, following the integer-money rule of invariant 10.
Prices come from a dated snapshot in `core/constants.py`
(`MODEL_PRICES_MICROCENTS_PER_MTOK`, checked 2026-07-29), not a runtime
fetch. For the pinned `claude-opus-4-7` that is $5 / $25 per million
input / output tokens, with cache reads at 0.1x input and cache writes at
1.25x. `price_call` raises on a model id missing from the table, because
pricing an unknown model at zero would produce a ledger that looks complete
but reports no spend.

**Billed vs api_equivalent.** Each recorded call carries a `cost_basis`.
`billed` is money actually charged per token: the API runtime, or the Agent SDK
runtime when an API key is set. `api_equivalent` is the API list price applied
to tokens a flat-rate subscription consumed. It is handy for comparing runs
and sizing what an API deployment would cost, but nobody was invoiced that
amount, so do not add it to a bill. Because the SDK's per-message output
counts are streaming snapshots, the SDK runtime reconciles a turn's output
tokens to the result message's total, applying the remainder to the turn's
final call, so the ledger's output tokens match what the turn really used.

**Drain points.** Two kinds of row carry `llm_calls_since_last_action` and
`cost_microcents_since_last_action`:

- **Gated `outcome` rows.** `confirm_booking` and `cancel_booking` drain the
  meter when they emit their outcome, on every path, including the one where
  the provider raises.
- **`session_cost`.** When a session ends (REPL exit, scenario end, web
  session eviction), whatever is still on the meter is written as one
  `session_cost` row with its own `action_id`, outside the four-row gated
  contract. If the meter is empty, no row is written.

Every recorded call therefore lands on exactly one row, and summing the cost
field over the log gives the session's recorded spend.
`tests/unit/test_cost_conservation.py` checks that over a multi-turn session
mixing gated and read-only tools.

**Tail loss, and what recovered it.** Before `session_cost`, every call
after the last gated drain was lost: the final reply, plus any read-only
turns after it. In the stubbed fixture
(`tests/unit/test_cost_ledger_end_to_end.py`, book-then-cancel in seven
calls) that was **525,000 of 2,100,000 microcents (25%)**, the final text
reply alone. It is now recorded on the `session_cost` row. A figure from
real scenario runs is not here: measuring it needs `make transcripts`, which
makes paid API calls, so it is deferred to
[`docs/FOLLOWUPS.md`](FOLLOWUPS.md).

**Attribution limits.** The ledger conserves session totals. It does not
attribute cost to actions, and a reader must not read it that way:

- **Session-scoped, both over and under.** An outcome row's cost is
  everything recorded since the previous drain, not that action's cost. It
  over-counts by including every conversational turn since the last gated
  action. It under-counts by leaving out the action's own wrap-up call (the
  model call after the tool returns), which lands on the next gated row or
  on `session_cost` instead.
- **First taker wins.** If one model response holds two gated tool calls,
  the first to emit its outcome drains everything and the second reports
  zero.
- **Billed but unrecorded.** If `client.messages.create` raises after the
  SDK's internal retries were already billed, nothing reaches the meter. The
  ledger under-reports spend by those calls.
- **Web interleaving.** The web surface does not serialize turns per
  session, so two turns on one session share a meter and can drain each
  other's calls. A turn still running on a session that LRU eviction has
  dropped records onto a meter nobody drains again.
- **Shutdown loss.** Stopping the web server discards every live session's
  undrained meter. `session_cost` covers eviction, not process exit.

All of these are tracked in [`docs/FOLLOWUPS.md`](FOLLOWUPS.md).

**Reproducibility caveat (invariant 9).** Token counts, and so costs, vary
from run to run. The pinned model is an extended-thinking model that rejects
`temperature`, so the length of its reasoning changes between runs.
`FrozenClock` and the seeded RNG make the action-log *structure*
reproducible, but not the numbers on it. The unit tests assert exact totals
only because they stub the SDK with fixed token counts. A real run's ledger
is an audit of what that run spent, not a reproducible figure.

---

*See [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) for layer + port structure,
core flow, and type contracts.*
