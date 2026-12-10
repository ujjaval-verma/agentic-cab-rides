# Plan: fix(cost): count Agent SDK usage once per message and label its cost basis

Issue: #31

## Goal

The Agent SDK runtime should record one priced `LLMCall` per assistant message. Its output tokens for a turn should add up to the `ResultMessage.usage` total, not to the per-message placeholder. Every cost entry should also say whether its cost was actually billed or is an API-price equivalent.

Starting point: [`src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`](../../src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py) already removes duplicate calls by `message_id` (`_Turn.note_assistant` / `flush`). It is only tested with two `tool_use` blocks, though. The real gaps are these:

- `on_result` never reads `ResultMessage.usage`.
- The fake CLI's result frame reports `{"input_tokens": 0, "output_tokens": 0}`.
- `LLMCall` has no cost-basis field.

## Acceptance criteria

- SDK runtime records usage exactly once per assistant `message.id`; a test with a two-block message records one call.
- Output tokens reconcile to `ResultMessage.usage.output_tokens` for the turn.
- Each cost entry carries `cost_basis: "api_equivalent"` (subscription) or `"billed"` (API key); WRITEUP explains the difference.

## Invariants touched

- **1 (layer direction).** `CostBasis` is a core type in `core/types.py`. Each runtime adapter stamps it on the calls it records. Which basis an SDK runtime uses is decided only in `composition.py`. The agent and tools never see it, so no upward edge is added.
- **6 (action log rows).** No row kind is added or removed. `cost_basis` appears inside each `llm_calls_since_last_action` entry because `core/pricing.py::cost_fields` already dumps the whole model. The four-row and two-row shapes and `session_cost` stay as they are.
- **8 (PII at the log boundary).** The new unreconciled-output warning logs only the runtime name and integer token counts. It never logs session ids, message ids or text.
- **9 (determinism).** The fake CLI's placeholder and result totals are fixed values that come from the `ScriptedBrain` steps. Nothing reads the clock or uses randomness.
- **10 (money).** Cost stays in integer microcents from `price_call`. The SDK's float `total_cost_usd` is still never read.
- **13 / 14 / 15.** No `TODO`s; follow-ups go to `docs/FOLLOWUPS.md`. Logging goes through `structlog`. No key value is ever read or logged: composition checks only that the key variable is present, as it already does.

## Tasks

1. **Add `cost_basis` to `LLMCall`; the API runtime stamps `"billed"`.**
   - Files:
     - `src/agentic_cab/core/types.py`: add `CostBasis = Literal["api_equivalent", "billed"]` and a required `cost_basis: CostBasis` on `LLMCall`.
     - `src/agentic_cab/adapters/model_runtime/anthropic_api.py`: pass `cost_basis="billed"`.
     - Add the field to the existing `LLMCall(...)` calls in `tests/unit/test_cost_ledger.py`, `tests/unit/test_cost_meter.py`, `tests/unit/test_session_cost.py` and `tests/unit/test_web_app_routes.py`.
   - Failing tests first:
     - In `tests/unit/test_cost_ledger.py`, the outcome row's call dict (the existing `"provider": "anthropic"` expectation) also carries `"cost_basis": "billed"`.
     - A new case in `tests/unit/test_cost_meter.py` checks that `LLMCall` rejects a `cost_basis` outside the two literals.

2. **SDK runtime: `cost_basis` set at construction, chosen by composition.**
   - Files:
     - `claude_agent_sdk.py`: add a `ClaudeAgentSdkRuntime(..., cost_basis: CostBasis = "api_equivalent")` keyword. Thread it through `_Turn` into `flush`.
     - `src/agentic_cab/composition.py` `build_model_runtimes`: pass `"billed"` when `ANTHROPIC_API_KEY` is present (Claude Code then bills the key, as the existing `model_runtime.sdk.api_key_present` warning says). Otherwise pass `"api_equivalent"`.
     - The cross-runtime parity checks must now leave out `cost_basis` as well as `provider`: `tests/unit/test_claude_agent_sdk_runtime.py` `test_payloads_and_history_match_the_api_runtime` and `tests/unit/test_model_runtime_gate_parity.py` (the `llm_call.pop("provider")` site).
   - Failing tests first:
     - `test_sdk_calls_default_to_api_equivalent` in `tests/unit/test_claude_agent_sdk_runtime.py`.
     - In `tests/unit/test_composition.py`: an SDK runtime built with the key in `environ` records `"billed"`, and one built without it records `"api_equivalent"`.

3. **Fake CLI: thinking blocks, placeholder per-message output, real result totals.**
   - Files:
     - `tests/_model_fakes.py`: add an optional `thinking: str = ""` on `Step`, settable from `tools(...)` / `reply(...)`. `FakeAsyncAnthropic` keeps ignoring it.
     - `tests/_fake_claude_cli.py`:
       - `_assistant_frames` emits a leading `{"type": "thinking", ...}` frame when `step.thinking` is set, with the same `message_id` and identical `usage`.
       - A new `CliLog.placeholder_output_tokens: int | None` replaces each frame's `output_tokens` with the placeholder when set.
       - The `result` frame's `usage.output_tokens` / `input_tokens` become the sums over the turn's real step usage, instead of `0`.
       - Update the module docstring to match.
   - Failing test first: `test_thinking_and_tool_use_blocks_of_one_message_record_one_call` in `tests/unit/test_claude_agent_sdk_runtime.py`. A step with `thinking="..."` plus one `tool_use` and `StepUsage(300, 40)`, then a reply, must record exactly 2 calls, with the first being `(300, 40)`. This is the AC 1 regression pin. If it does not pass once the fake can emit thinking frames, fix `on_assistant` in this task.

4. **Reconcile output tokens to `ResultMessage.usage` in `on_result`.**
   - Files: `claude_agent_sdk.py`.
     - Before `flush()`, `_Turn.on_result` reads `msg.usage["output_tokens"]` when it is an int.
     - The turn's last pending call is the final text message. It is never flushed by a tool call, so it is always still pending at the result. Set its output to `result_total − (output already recorded this turn + output of the other pending calls)`, through an `output_override` field on `_PendingCall`. Price it with `price_call` as usual.
     - If no call is pending, or the remainder would be negative (calls already drained into an outcome row cannot be changed), leave the calls as they are and log `model_runtime.sdk.output_unreconciled` with counts only.
     - `model_runtime.turn` then logs the reconciled `output_tokens`.
     - Update the Metering bullet of the module docstring.
   - Failing tests first, in `tests/unit/test_claude_agent_sdk_runtime.py`:
     - `test_output_tokens_reconcile_to_result_usage`: run a three-step turn with `placeholder_output_tokens=1`. The sum of the recorded calls' `output_tokens` must equal the result frame's total, and the last call's `cost_microcents` must match `price_call` for the reconciled count.
     - `test_unreconcilable_output_logs_warning_and_keeps_calls`: a result total below the already-recorded sum produces the warning event and leaves the calls unchanged.
     - The existing `test_one_llm_call_per_message_id_even_when_split` and the API parity test must stay green, with no placeholder, so the remainder is 0.

5. **Docs: explain cost basis and reconciliation.**
   - Files:
     - `docs/ARCHITECTURE.md`: in the `session_cost` row example and in "What the cost fields mean", add `cost_basis` and the rule for picking it (API runtime and SDK-with-key → `billed`; SDK on a subscription → `api_equivalent`, notional). Note that SDK output tokens come from `ResultMessage.usage` and are applied to the turn's final call.
     - `docs/WRITEUP.md` §4 "The cost ledger": a paragraph on `billed` vs `api_equivalent`. The first is money actually charged per token. The second is the API list price applied to tokens a flat-rate subscription consumed: useful for comparison, not an invoice. Also explain why SDK output tokens are reconciled to the result total.
   - Test: none, docs only. Gated by `make verify`.

## risk: none

The reconciliation only changes `_Turn.pending` inside `on_result`, which runs after every tool wrapper of the turn has finished. It changes no gate, idempotency key, fingerprint or locking.

## Out of scope

- Reading `apiKeySource` from Claude Code's init frame to detect billing, instead of checking whether the key variable is present in composition.
- Reconciling input or cache tokens to `ResultMessage.usage`.
- Reading `ResultMessage.model_usage` or `total_cost_usd`.
- Keeping thinking blocks in the translated history.
- Re-rendering `transcripts/`, which makes paid calls (already deferred in FOLLOWUPS).
- The ledger attribution limits already listed in WRITEUP §4.

Self-check: AC 1 → Task 3; AC 2 → Task 4; AC 3 → Tasks 1, 2 and 5.
