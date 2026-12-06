# Plan: capture approval evidence and prove approved == executed (#56)

> **Scope check:** 8 tasks. No git hook, `CLAUDE.md` invariant or SQL schema change is needed. These are the choices the issue leaves open:
>
> - **The name `ConfirmationDetails`.** The open entry in [FOLLOWUPS](../FOLLOWUPS.md) uses this name for a typed `ConfirmationRequest.details`. The issue uses it for the approval evidence. This plan does both:
>   - `ConfirmationDetails` in `core/types.py` becomes the evidence model.
>   - The untyped `ConfirmationRequest.details: dict[str, Any]` is replaced by a typed `displayed_price: Money`.
>   - That closes the FOLLOWUPS entry. The route fields for the web modal stay deferred under the existing Product/UX entry, which gets reworded.
> - **The channel attests to what it showed, and the tool checks it.** Each channel computes the presented-payload hash from the request it actually rendered. `run_gated` recomputes the hash from the request it sent and compares the two. Without this check the recorded hash would only be the channel's own claim.
> - **Fail closed.** An approval with no evidence is rejected. Every ad-hoc test channel that approves therefore has to build evidence (task 5).
> - **Offline evidence only.** The committed `transcripts/*.md` files will be out of date. Re-rendering them needs live model calls and an API key, so it cannot be done offline (see Out of scope). No recorded fixtures need regenerating: the geocode fixtures are unaffected, and the repo has no recorded model-call files.

## 1. Goal

Every approved gated action has a `verified` row that records, as a typed `ConfirmationDetails`, exactly what the approver was shown, when, through which channel and by whom. Just before the provider call, the tool proves that the fingerprint the approver saw is the fingerprint being executed. A mismatch aborts with a logged rejection.

## 2. Acceptance criteria

- The `verified` row records: presented-payload hash, option fingerprint, displayed price, `presented_at`, `decided_at`, channel, approver id (typed `ConfirmationDetails`, replacing the FOLLOWUPS entry).
- Before execution, the tool checks the fingerprint the approver saw equals the fingerprint being executed; mismatch aborts with a logged rejection (test).
- Scenario invariants assert evidence fields are present on every approved action.

## Design decisions

**Types (`src/agentic_cab/core/types.py`).**

- `ConfirmationChannelKind = Literal["cli", "web", "scripted"]` moves here from `core/ports.py`. `ports.py` re-exports it so existing imports keep working, and `types.py` never imports `ports.py`.
- New model:

  ```python
  class ConfirmationDetails(BaseModel):
      model_config = ConfigDict(frozen=True, extra="forbid")
      presented_payload_hash: str      # sha256 of the canonical ConfirmationRequest as rendered
      option_fingerprint: str          # req.fingerprint the approver saw
      displayed_price: Money           # confirm: option price; cancel: quoted fee
      presented_at: AwareDatetime
      decided_at: AwareDatetime
      channel: ConfirmationChannelKind
      approver_id: str | None          # server-issued principal; None unless approved
  ```

**Port (`src/agentic_cab/core/ports.py`).**

- `ConfirmationRequest`: `details: dict[str, Any]` is replaced by `displayed_price: Money`.
- `ConfirmationResult` gains `evidence: ConfirmationDetails | None = None`. The default keeps never-approving fakes, such as the scenario 08 `_no_prompt` fake, valid.
- New helper `confirmation_evidence(req, *, presented_at, decided_at, channel, approver_id) -> ConfirmationDetails`. Every channel and test fake builds evidence through it, so the hash rule lives in one place.
- `approved_at` stays, for compatibility with existing rows and checkers.

**Hash (`src/agentic_cab/core/fingerprint.py`).**

- New `presented_payload_hash(request: BaseModel) -> str`: sha256 of `canonical_json(request.model_dump(mode="json"))`.
- It shares a private digest helper with `fingerprint()`. `fingerprint()` keeps its signature, and its own FOLLOWUPS entry (tighten the parameter to `Option`) stays open.

**Where it lands on the row.**

- `verified.checks.confirmation.evidence.{...}`. `checks.confirmation` is still the `ConfirmationResult` verbatim, as the architecture doc already says.
- On the ok path, `checks.approval_fingerprint_match: true` is added.

**The check in `run_gated`.**

- `GatedAction` gains a required field `fingerprint_of: Callable[[T], str]`.
- In `_authorize`, after the post-approval recheck and the second policy evaluation (the last step before `verified(ok)`), with `subject` being the exact object handed to `execute`, all of these must hold:
  - `evidence is not None`
  - `evidence.presented_payload_hash == presented_payload_hash(gate)`, where `gate` is the request after any escalation edit, i.e. the object passed to `channel.request`
  - `evidence.option_fingerprint == gate.fingerprint == action.fingerprint_of(subject)`
- Any failure returns `Rejection("approval mismatch", {"approval_check": {"evidence_present": …, "payload_hash_match": …, "fingerprint_match": …}})`.
  - This goes through the existing `_reject` path: `verified(rejected)` then `outcome(rejected)`, with no `executed` row.
  - It also emits a structlog warning `gated.approval_mismatch`, carrying the scope only.
  - The claim is released by the existing `release_on_exit` path. The ARCHITECTURE table row "post-approval check failed → Released → prompts again" already covers this.
- What each tool passes as `fingerprint_of`:
  - confirm: `lambda d: fingerprint(d.option_snapshot)`. This is recomputed on the verified draft actually sent to the provider; it is not the stored `draft.fingerprint`.
  - cancel: `lambda b: _cancel_fingerprint(b.booking_id, fee_cents, status_at_quote)` on the re-read booking. Fee and status drift is still caught first by `_reread_and_requote`.

**How each channel fills the evidence.**

| Channel | `presented_at` | `decided_at` | `approver_id` |
|---|---|---|---|
| `ScriptedConfirmationChannel` | `FrozenClock.now()` | the same instant, so it is deterministic | `"scripted"` on approve, None on decline; `channel="scripted"` |
| `CLIConfirmationChannel` | `clock.now()` just before writing the prompt to stderr | `clock.now()` after `readline()` | principal id on approve, None on decline; `channel="cli"` |
| `WebConfirmationChannel` | `clock.now()` at publish, stored per `subject_id` with the future | `clock.now()` in `resolve()`, or at timeout | session principal on approve, None otherwise; `channel="web"` |

- For the web channel, `clock` becomes a required argument. Production already passes it.
- The future now carries an internal decision `(approved, decided_at)`, and `request()` builds the `ConfirmationResult` with evidence. `approved_at` also moves from `datetime.now(UTC)` to the clock.
- Evidence is filled on decline and timeout too. Only approved actions are required to have it.

**Test fakes.**

- `tests/_fakes.py` gains `approve(req, clock, *, approver="spy") -> ConfirmationResult`, built through `confirmation_evidence(...)` with `channel="scripted"`.
- `CapturingChannel` and every ad-hoc approving channel use it:
  - `tests/unit/test_tool_cancel.py`: about 9 sites
  - `tests/unit/test_tool_confirm.py`: the inline `CapturingChannel`
  - `tests/unit/test_gated.py`: `_SlowHuman` gets it through inheritance

**Replays (invariant 2).**

- `_recall` is unchanged and never calls the channel.
- A replayed `verified` row carries `checks.idempotency: "recalled"` and the policy identity, with no `checks.confirmation` and no `evidence`.
- The canonical evidence is on the original action's `verified` row. An auditor joins them through `executed.idempotency_key`: the replayed and original `executed` rows share the key, and the original has `replayed: false`.
- The `on_recalled` new-key path re-enters `run_gated` with a full gate, so it produces fresh evidence.

## 3. Invariants touched

See [CLAUDE.md](../../CLAUDE.md).

- **1 Layering.** `ConfirmationDetails` is in `core/types.py`, the helper in `core/ports.py` and the hash in `core/fingerprint.py`. Channels (adapters and `web/`) import core only. Tools import no adapter. `tests/unit/test_import_boundaries.py` stays green.
- **2 Structural gate.** `run_gated` keeps the only `channel.request` call. The new check can only reject; it can never approve. Replays still do not invoke the channel: a replayed `verified` row has `idempotency: "recalled"` and no evidence, and links to the original approval's evidence through the shared `idempotency_key`. The approver identity is still set server-side inside each channel and is never client-supplied.
- **3 Fingerprint.**
  - The prepare→confirm check in `_validate_draft` is unchanged.
  - A second check binds approval to execution: what the approver saw must equal `fingerprint_of(subject)`, the object sent to the provider. A draft edited while the prompt is open still cannot reach the provider (`test_provider_receives_the_verified_draft_not_a_re_read` stays green).
  - The option fingerprint digest does not change, so open drafts survive the upgrade.
- **5 Idempotency.** Key derivation, `claim_or_recall` and finalize are unchanged. A mismatch releases the claim through the existing path, so a retry prompts again.
- **6 Row kinds.** Still `requested` → `verified` → `executed` → `outcome`. A mismatch logs `requested`, `verified(rejected, "approval mismatch")`, `outcome(rejected)`, and no `executed` row.
- **8 PII.**
  - The presented payload (summary text with route stops) is hashed. Only the hex digest is logged, and the summary is never written to the log.
  - The hash input includes the draft or booking ULID and the fingerprint, so the digest cannot be brute-forced back to an address.
  - `displayed_price` is `Money`, and `approver_id` is a server-issued ULID or `"scripted"`.
  - A test proves `redact()` leaves the evidence untouched: hex and ISO timestamps do not match `_PHONE`.
  - The hash chain covers the new fields automatically. `core/audit_chain.py` is unchanged.
- **9 Determinism.**
  - `presented_at` and `decided_at` come from the injected `Clock`. Under `FrozenClock` the scripted channel's timestamps are bit-stable.
  - The web channel stops calling `datetime.now()` for `approved_at` and the evidence timestamps. Its timeout deadline arithmetic still uses wall time; see Out of scope.
- **10 Money.** `displayed_price` is `Money`, with no floats.

## 4. Tasks

Each task is one commit and leaves `make verify` green.

### 1. `ConfirmationDetails`, payload hash, optional `evidence` field

**Files:** `src/agentic_cab/core/types.py`, `src/agentic_cab/core/ports.py`, `src/agentic_cab/core/fingerprint.py`, `tests/unit/test_types.py`, `tests/unit/test_fingerprint.py`

**Failing tests first:**

- `ConfirmationDetails` is frozen and rejects extra keys, naive datetimes and an unknown `channel`.
- `ConfirmationChannelKind` imported from `ports` is the same object as the one in `types`.
- `presented_payload_hash` is stable across dict key order, and changes when `summary`, `fingerprint` or `displayed_price` changes.
- `confirmation_evidence(req, …)` sets `option_fingerprint == req.fingerprint` and `presented_payload_hash == presented_payload_hash(req)`.

**Implement:** the models, the helper and the hash function as designed. `ConfirmationResult.evidence` defaults to None. Purely additive.

### 2. Type the request: `displayed_price: Money` replaces `details: dict`

**Files:** `src/agentic_cab/core/ports.py`, `src/agentic_cab/tools/confirm.py`, `src/agentic_cab/tools/cancel.py`, `src/agentic_cab/adapters/state_store.py`, every test that builds a `ConfirmationRequest`:

- `tests/unit/test_gated.py`, `test_scripted_channel.py`, `test_cli_confirmation.py`, `test_web_confirmation_channel.py`, `test_web_channel_restart.py`, `test_web_app_routes.py`, `test_web_origin.py`, `test_state_store_pending_confirmations.py`, `test_tool_cancel.py`

**Failing tests first:**

- In `test_tool_confirm.py`, the captured gate has `displayed_price == draft.option_snapshot.price`.
- In `test_tool_cancel.py`, the `details` assertion becomes `displayed_price == Money(500, "USD")`. The binding to `fee_cents` and status is now asserted through the fingerprint.
- In `test_state_store_pending_confirmations.py`, a pending row whose `request_json` no longer validates (old shape) is treated as expired by `list_pending_confirmations`: it is dropped and `state_store.pending_confirmation_undecodable` is logged. Without this, the web startup flush would raise.

**Implement:** the field swap and the two gate constructions. Add the defensive skip in the state store.

### 3. Scripted and CLI channels populate evidence

**Files:** `src/agentic_cab/adapters/confirmation/scripted.py`, `src/agentic_cab/adapters/confirmation/cli.py`, `tests/unit/test_scripted_channel.py`, `tests/unit/test_cli_confirmation.py`

**Failing tests first:**

- Scripted approve: evidence has all 7 fields, `presented_at == decided_at == clock.now()`, `channel == "scripted"` and `approver_id == "scripted"`.
- Scripted decline: evidence is present with `approver_id is None`.
- CLI, using a stepping fake clock: `presented_at` is read before the prompt is written and `decided_at` after the tty read. Approve gives `approver_id == principal_id`, and the payload hash matches the request.
- `test_reads_from_tty_path_not_stdin` stays green.

### 4. Web channel populates evidence from the injected clock

**Files:** `src/agentic_cab/web/channel.py`, `tests/unit/test_web_confirmation_channel.py`, `tests/unit/test_web_channel_restart.py`

**Failing tests first:**

- With a `FrozenClock`: `presented_at` is the clock value at publish, and `decided_at` is the clock value at `resolve()` after `tick()`. `approved_at` comes from the clock.
- Timeout gives evidence with `approver_id is None` and `channel == "web"`.
- Constructing without `clock` is a `TypeError`.
- The test helper that builds the channel passes a clock.

**Implement:** make `clock` required, keep `presented_at` per `subject_id`, and resolve the future with an internal decision.

### 5. Test fakes carry evidence

**Files:** `tests/_fakes.py`, `tests/unit/test_tool_cancel.py`, `tests/unit/test_tool_confirm.py`

**Failing test first:** a `_fakes` self-test checks that `approve(req, clock).evidence` matches `confirmation_evidence(req, …)`.

**Implement:** add the `approve` helper and switch every approving fake to it. This is test-only, and it has to land before the fail-closed check in task 6.

### 6. Prove approved == executed in `run_gated`

**Files:** `src/agentic_cab/tools/gated.py`, `src/agentic_cab/tools/confirm.py`, `src/agentic_cab/tools/cancel.py`, `tests/unit/test_gated.py`, `tests/unit/test_tool_confirm.py`, `tests/unit/test_tool_cancel.py`

**Failing tests first:**

- **Mismatch (the acceptance-criterion test).** A channel returns approved evidence whose `option_fingerprint` differs from the gate's. Expected:
  - the rows are `verified(result="rejected", reason="approval mismatch")` then `outcome(rejected)`, with no `executed` row
  - `checks.approval_check.fingerprint_match is False`
  - `execute` is never called and the claim is released, so a retry with an honest channel prompts again and confirms
  - `capture_logs` shows `gated.approval_mismatch`
- A `recheck` that returns a subject whose `fingerprint_of` differs from what was shown is rejected the same way.
- `approved=True` with `evidence=None` is rejected with `evidence_present: False`.
- A presented-payload hash mismatch is rejected with `payload_hash_match: False`.
- Escalation case: the hash is checked against the request after the `Policy:` line was added, and it passes.
- Replay: the replayed `verified` row has `checks.idempotency == "recalled"` and no `confirmation`. The channel is not called, and the original row's evidence shares the replayed `executed` row's `idempotency_key`.
- Confirm happy path, read back from `JSONLActionLog`: `checks.confirmation.evidence` has all 7 fields, `option_fingerprint == draft.fingerprint`, `displayed_price` equals the option price and `approval_fingerprint_match is True`. Reading it back also proves `redact()` and the hash chain leave it intact.
- Cancel happy path: `displayed_price` equals the fee.

**Implement:** the `fingerprint_of` field, the check, the ok-path flag, and wire `fingerprint_of` into both tools.

### 7. Scenario invariant: `approval_evidence_present`

**Files:** `src/agentic_cab/scenarios/invariants.py`, `scenarios/01_happy_path.yaml`, `02_price_comparison.yaml`, `03_bad_address.yaml`, `04_surge_on_confirm.yaml`, `05_cancellation.yaml`, `06_cross_session_dedup.yaml`, `07_track_then_cancel_fee.yaml`, `tests/scenarios/test_invariant_checkers.py`, `tests/scenarios/test_repl_web_parity.py`

**Failing tests first:**

- In `test_invariant_checkers.py`, the checker passes when every approved, non-replayed action has all 7 evidence fields non-null (including `approver_id`) and `approval_fingerprint_match: true`.
- It fails when any field is missing or null, or when the flag is false.
- It ignores rejected actions and `idempotency: "recalled"` replays.
- The offline twin `test_scenario_07_track_then_cancel_fee.py` exercises it against a real log for both `confirm_booking` and `cancel_booking`, once the YAML lists it.

**Implement:**

- Register the checker in `CHECKERS` (keeps `test_scenario_invariant_kinds_are_known` green).
- Add `{kind: approval_evidence_present, tool: confirm_booking}` to 01–07, plus `tool: cancel_booking` to 05 and 07. Scenario 08 has no approvals and is left unchanged.
- In the parity normalizer, strip `evidence.{presented_at, decided_at, option_fingerprint, presented_payload_hash}`, which change between paths just like `approved_at` and `fingerprint`.
- `make transcripts-ci` keeps passing offline: in `--dry-run` it validates only the required YAML keys.

### 8. Docs

**Files:** `docs/ARCHITECTURE.md`, `docs/FOLLOWUPS.md`

**Failing test first:** none (docs only). `make verify` stays green.

**Implement:**

- ARCHITECTURE:
  - `run_gated` step list: a new step between 7 and 8 for the approval check.
  - Audit map rows 2 and 3: add `tools/gated.py::_authorize` approval check and `core/fingerprint.py::presented_payload_hash`.
  - Ports row for `ConfirmationChannel`: mention evidence.
  - Action-log `verified` example and prose: the `evidence` object, the replay join rule, and that the summary is hashed, not logged.
- FOLLOWUPS:
  - Delete "Typed ConfirmationRequest.details" and "Optionally tighten `gate_invoked_for_tool` to require `channel`" (the new checker requires `channel`).
  - Reword the web-modal Product/UX entry so the route fields are typed onto `ConfirmationRequest` later.
  - Add to the Operational entry on stale transcripts: re-rendered transcripts will show `checks.confirmation.evidence` and the new invariant line.
  - Add an entry: `WebConfirmationChannel` timeout deadline still uses wall time.

## 5. Risk

`risk: gate fingerprint`

The gate decision path and a new fingerprint comparison change. Idempotency logic itself is untouched: a mismatch uses the existing release path, and replays are unchanged.

## 6. Out of scope

- Re-rendering `transcripts/*.md`. It needs live model calls and an API key, so it cannot be done offline; it is tracked in FOLLOWUPS. No geocode fixtures or recorded model calls need regenerating.
- Typed route fields on `ConfirmationRequest` for the web modal card (Product/UX FOLLOWUPS entry).
- The `ConfirmationResult` coherence validator, and filtering `approved_at: null` on declines (both stay in FOLLOWUPS).
- Moving the web channel's timeout deadline arithmetic onto the `Clock` (new FOLLOWUPS entry).
- Persisting evidence into SQLite or the idempotency table. JSONL stays the audit record (invariant 7).
- A scenario `chain_intact` checker (existing FOLLOWUPS entry).
- Tightening `fingerprint()` to accept `Option` only.

## 7. Self-check

Criterion 1 (evidence recorded as a typed `ConfirmationDetails`, FOLLOWUPS entry closed) is covered by tasks 1–5 and 8. Criterion 2 (fingerprint check before execution, rejection logged on mismatch, with a test) is covered by task 6. Criterion 3 (scenario invariants check evidence on every approved action) is covered by task 7.
