# Plan: `ModelRuntime` port, Claude subscription by default, API key optional (#30)

> **7 tasks.** No gate, git hook or `CLAUDE.md` invariant text changes.
>
> **Test churn to flag for review.** Eleven test files build a sync `Anthropic` stub and inject it with `patch("<module>.Anthropic", ...)`. Once every surface gets its model through the port, and the API path moves to `AsyncAnthropic`, those patch targets no longer exist. The files are `test_agent_loop_cost`, `test_chat_repl`, `test_chat_history_redaction`, `test_cost_conservation`, `test_cost_ledger_end_to_end`, `test_runner_geocode_cache_path`, `test_scenario_runner_meter_identity`, `test_scenario_runner_session_cost_failure`, `test_scenario_runner_turn_ids`, `test_web_app_routes` and `test_web_origin`.
>
> The fix is a shared helper, `tests/_fakes.py::api_runtime(stub)`. It wraps an existing sync `MagicMock` stub in an async client and returns an `AnthropicApiRuntime`. Tests then pass it through the new `model_runtime=` keyword. **Only the injection lines change; no assertion changes.** The spies on `agentic_cab.{agent.chat,scenarios.runner,web.app}.run_turn` keep working because `agent/loop.py::run_turn` stays, with a runtime as its first positional argument.
>
> **Dependency.** `claude-agent-sdk` is **not** in `pyproject.toml` or `uv.lock` today. Task 4 adds it with `uv add` and commits `uv.lock`.

## Goal

Make the model "brain" a swappable adapter behind a `ModelRuntime` port, the same way the ride platform is.

- **Default (`sdk`):** `ClaudeAgentSdkRuntime`. It drives the user's own Claude Code login through the Agent SDK, so `make repl` and `make web` run on a subscription with no `ANTHROPIC_API_KEY`.
- **Opt-in (`api`):** `AnthropicApiRuntime`. This is today's tool-use loop, moved onto `AsyncAnthropic` so no model call blocks the web event loop.
- **Selection:** `AGENTIC_CAB_MODEL_RUNTIME=sdk|api`, resolved in `RuntimeSettings`.
- **Wiring:** runtimes are built only in the composition root.
- **Unchanged:** tool bodies, the confirmation gate, fingerprint, re-quote and idempotency.

## Acceptance criteria

- `ModelRuntime` port in `core/ports.py`; adapters `ClaudeAgentSdkRuntime` (default) and `AnthropicApiRuntime` (today's loop on `AsyncAnthropic`), selected by `AGENTIC_CAB_MODEL_RUNTIME=sdk|api`.
- With no `ANTHROPIC_API_KEY` set and a logged-in Claude Code, `make repl` completes a discover → prepare → confirm flow.
- SDK runtime: custom system prompt replaces the Claude Code default (per-turn input tokens stay within ~2× of the API path for the same turn); built-in tools disabled; only catalog tools callable; model pinned from `core/constants.py`.
- Confirmation gate, fingerprint, re-quote, idempotency behavior unchanged: the gated-action scenario invariants pass on both runtimes.
- No model call blocks the web event loop.
- README states it runs on your own Claude Code login (personal use) or an API key.

## Invariants touched

- **1. Layer direction.**
  - `ModelRuntime` lives in `core/ports.py`. It is typed only with core types: tool defs are `list[dict[str, Any]]` and handlers are a `Mapping[str, Callable[[dict], Awaitable[dict]]]` alias defined in core. `tools/catalog.py::ToolHandler` is structurally identical.
  - Both adapters live in `src/agentic_cab/adapters/model_runtime/`.
  - Adapters must not import `agent/`, so `SYSTEM_PROMPT` and `MODEL_ID` are passed in by `composition.py` through the constructor.
  - `agent/` stops importing `anthropic`. Today `agent/loop.py` and `agent/chat.py` both import it; afterwards the agent sees only the port.
  - `test_import_boundaries.py` gains three checks:
    - `agent/` imports neither `anthropic` nor `claude_agent_sdk`;
    - `adapters/` imports nothing from `agent`, `tools` or the shell modules (true today);
    - the two runtime classes are added to `_COMPOSED_ADAPTERS`, so only `composition.py` constructs them.
- **2. Structural confirmation gate.**
  - The SDK runtime turns each catalog handler into an in-process MCP tool that calls the **same** handler closure from `build_handlers`. `confirm_booking` and `cancel_booking` therefore still reach their `ConfirmationChannel` through the catalog, and nowhere else.
  - The SDK permission layer (`tools=[]`, `allowed_tools=["mcp__cab__*"]`, `setting_sources=[]`) only limits *which* tools exist. It never stands in for the y/n decision.
  - No `confirmed` parameter appears anywhere.
  - The CLI still reads `/dev/tty`. The SDK child process talks over pipes, not the terminal.
  - Proven on both runtimes by Task 6.
- **3, 4, 5. Fingerprint, re-quote, idempotency.** Tool bodies don't change. Task 6 runs the YAML invariants of scenarios 01, 04 and 05 on both runtimes, plus two extra cases:
  - decline → `release_claim` → retry prompts again;
  - an idempotent replay does not prompt again.

  The replay case covers the SDK re-sending a gated tool call after a tool error.
- **6. Action-log rows.**
  - Rows are still emitted only by the tool handlers. Task 6 checks that the normalized action logs from the two runtimes are identical.
  - `session_cost` still drains at all three session ends.
  - The SDK returns usage once per turn (`ResultMessage.usage`), so the SDK runtime records **one `LLMCall` per turn**, with provider `"claude-agent-sdk"`. Cost is still conserved, but calls are grouped per turn instead of per model call. [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md) "What the cost fields mean" will say so.
- **8. PII redaction.**
  - Runtime log events (`model_runtime.turn`) carry the runtime name and token counts only, never prompt or tool text.
  - Chat history still goes through `write_chat_history` redaction.
  - The README will note that Claude Code keeps its own session transcript in the user's Claude Code config dir, outside the repo.
- **9. Determinism.**
  - Both runtimes use `core/constants.py::MODEL_ID`. Neither sends `temperature`.
  - Scenario clock, RNG and store wiring are unchanged.
- **10. Money.** SDK cost is priced with `core/pricing.py::price_call` as an integer, API-equivalent notional cost. The SDK's float `total_cost_usd` is never used.
- **14. No `print()`.** Only structlog.
- **15. Public repo and secrets.**
  - No key is needed by default, and tests need neither a key nor a login.
  - In `sdk` mode, composition logs `model_runtime.sdk.api_key_present` when `ANTHROPIC_API_KEY` is exported, because Claude Code would then bill the key. It logs the variable's presence only, never its value.

## Tasks

### 1. Runtime selection setting

- **Files:** `src/agentic_cab/core/settings.py`, `.env.example`, `tests/unit/test_runtime_settings.py`, `tests/unit/test_runtime_config_surface.py`.
- **Change:**
  - Add `MODEL_RUNTIME_ENV = "AGENTIC_CAB_MODEL_RUNTIME"` and a field `RuntimeSettings.model_runtime: Literal["sdk", "api"]`. Unset or empty means `"sdk"`; any other value raises `ValueError` naming the variable. `with_overrides` is unchanged.
  - In `.env.example`, add `# AGENTIC_CAB_MODEL_RUNTIME=sdk`. Change the `ANTHROPIC_API_KEY` header from "Required" to "Optional: only for AGENTIC_CAB_MODEL_RUNTIME=api".
- **Failing tests first:**
  - `test_runtime_settings.py`: default is `sdk`; `api` is accepted; `" "` falls back to the default; `"gpt"` raises.
  - `test_runtime_config_surface.py`: add `"AGENTIC_CAB_MODEL_RUNTIME": "sdk"` to `_VARS`.

### 2. `ModelRuntime` port and the agent seam

- **Files:** `src/agentic_cab/core/ports.py`, `src/agentic_cab/agent/loop.py`, `src/agentic_cab/agent/chat.py`, `tests/unit/test_import_boundaries.py`, new `tests/unit/test_model_runtime_port.py`.
- **Change:**
  - Add a `@runtime_checkable` Protocol `ModelRuntime` with `async def run_turn(self, *, user_message, history, tools, handlers, meter, clock) -> tuple[str, list[dict[str, Any]]]`, plus a core `ToolCallable` alias.
  - `agent/loop.py::run_turn(runtime: ModelRuntime, *, ...)` becomes a thin delegate. Its keyword names and return value stay the same, so the existing spies keep working. The Anthropic loop body moves in Task 3.
  - `agent/chat.py::repl_loop` takes `runtime: ModelRuntime` instead of `client: Anthropic`.
- **Failing tests first:**
  - `test_model_runtime_port.py`:
    - a fake runtime satisfies `isinstance(fake, ModelRuntime)`;
    - `agent.loop.run_turn` forwards every keyword unchanged and returns the fake's `(text, history)` as is.
  - `test_import_boundaries.py`, new rule: `agent/*` must not import `anthropic` or `claude_agent_sdk`. It fails today on `agent/loop.py:9` and `agent/chat.py:19`.

### 3. `AnthropicApiRuntime` on `AsyncAnthropic`

- **Files:** new `src/agentic_cab/adapters/model_runtime/__init__.py` and `src/agentic_cab/adapters/model_runtime/anthropic_api.py`, `tests/unit/test_agent_loop_cost.py`, `tests/_fakes.py`, `tests/unit/test_import_boundaries.py`.
- **Change:**
  - Move today's loop into `AnthropicApiRuntime(client: AsyncAnthropic, *, model, system_prompt, max_tokens)`. Behavior is the same except `await client.messages.create(...)`: usage read defensively, record before the `stop_reason` branch, `json.dumps(result, default=str)` tool results, `provider="anthropic"`.
  - Log `model_runtime.turn` with the runtime name and the turn's total input tokens (`input + cache_read + cache_creation`) for the manual token comparison.
  - Add the `api_runtime(sync_stub)` helper to `tests/_fakes.py`.
- **Failing tests first:**
  - `test_agent_loop_cost.py`, retargeted to `AnthropicApiRuntime` through `api_runtime(...)`. All six assertions are unchanged. It fails on import first.
  - New `test_api_runtime_awaits_model_call_without_blocking`: the fake `create` is `async` and waits on an `asyncio.Event` that only a sibling task sets. The turn finishes only if the loop stays free while the model call is pending. A sync, un-awaited call would hit a coroutine object and fail.
  - `test_import_boundaries.py`:
    - no module in `src/` imports the sync `anthropic.Anthropic`;
    - `adapters/*` imports nothing from `agentic_cab.agent`, `agentic_cab.tools` or the shell modules.

### 4. `ClaudeAgentSdkRuntime`

- **Files:** `pyproject.toml` and `uv.lock` (via `uv add claude-agent-sdk`, pinned to a version that supports `tools=` and `setting_sources=`), new `src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`, new `tests/unit/test_claude_agent_sdk_runtime.py`, `tests/_fakes.py` (`FakeAgentSdk`).
- **Change:** add `ClaudeAgentSdkRuntime(*, model, system_prompt, query=claude_agent_sdk.query, server_factory=claude_agent_sdk.create_sdk_mcp_server)`. Constructing it touches nothing: no subprocess, no auth check. On each `run_turn`:
  1. Build one `@tool(name, description, input_schema)` wrapper per entry in `tools`. Each calls the catalog handler for `name` with `args` and returns `{"content": [{"type": "text", "text": json.dumps(result, default=str)}]}`, the same payload as the API path.
  2. Call `server_factory("cab", tools=...)`.
  3. Call `query(prompt=user_message, options=ClaudeAgentOptions(...))` with:
     - `system_prompt=<str>`: a plain string, not the Claude Code preset;
     - `tools=[]`;
     - `allowed_tools=["mcp__cab__*"]`;
     - `setting_sources=[]`;
     - `mcp_servers={"cab": server}`;
     - `model=model`;
     - `resume=<sdk session id from the previous turn>`.
  4. Translate the SDK messages into the same Anthropic-shaped history the API path builds. Assistant `text` and `tool_use` blocks keep the `mcp__cab__` prefix stripped from tool names, and the matching user `tool_result` blocks follow. Return `[*history, user, ...new]`.
  5. Record one `LLMCall` per `ResultMessage` (`provider="claude-agent-sdk"`, priced with `price_call`, cache fields defaulting to 0, latency from `clock.monotonic_ns`).
  6. Log `model_runtime.turn`.

  Each instance serializes its own turns with an `asyncio.Lock`, so interleaved web turns cannot race on `resume`. Keep the SDK types inside this module so pyright strict on `adapters/` stays clean.
- **Failing tests first** (`test_claude_agent_sdk_runtime.py`, run with `FakeAgentSdk`; no network, no login). `FakeAgentSdk` records the `SdkMcpTool` list passed to `server_factory` and the `options` passed to `query`. It replays a script by calling the recorded tool handlers and yielding real SDK message dataclasses. The tests assert:
  - **Options:** `system_prompt == SYSTEM_PROMPT` (a `str`), `tools == []`, `setting_sources == []`, `allowed_tools == ["mcp__cab__*"]`, `set(mcp_servers) == {"cab"}`, `model == MODEL_ID`.
  - **Tools:** the exposed tool names equal the `tools/catalog.py` names, and no other tool exists.
  - **Tool results:** the wrapper's tool-result text is byte-identical to the API runtime's `tool_result.content` for the same handler result.
  - **History:** for one scripted geocode → discover → prepare turn, the SDK runtime's returned history equals the API runtime's, with tool-use ids normalized.
  - **Metering and resume:** the meter receives one `LLMCall` with the `ResultMessage` usage. Turn 2 passes `resume` equal to turn 1's session id.
  - **Lazy and serialized:** `query` is not called until `run_turn`. Two concurrent `run_turn` calls on one instance run one after the other.
  - **Real server factory:** one test uses the real `create_sdk_mcp_server` with a fake `query` and asserts the `cab` server config is an in-process (`"sdk"`) server.

### 5. Composition, REPL and web on the port

- **Files:** `src/agentic_cab/composition.py`, `src/agentic_cab/web/app.py`, `tests/unit/test_composition.py`, `tests/unit/test_import_boundaries.py` (`_COMPOSED_ADAPTERS`), new `tests/unit/test_web_model_runtime.py`. Injection-line updates (no assertion changes) in `test_chat_repl.py`, `test_chat_history_redaction.py`, `test_web_app_routes.py` and `test_web_origin.py`.
- **Change:**
  - **Composition:**
    - Add `build_model_runtime(settings, *, environ)`:
      - `sdk` builds `ClaudeAgentSdkRuntime(model=MODEL_ID, system_prompt=SYSTEM_PROMPT)`, and logs `model_runtime.sdk.api_key_present` if the key variable exists in `environ`;
      - `api` builds `AnthropicApiRuntime(AsyncAnthropic(), model=MODEL_ID, system_prompt=SYSTEM_PROMPT, max_tokens=AGENT_MAX_TOKENS)`.
    - `run_repl(..., model_runtime: ModelRuntime | None = None)` passes the runtime to `repl_loop`.
    - Remove `from anthropic import Anthropic`.
  - **Web:**
    - `create_app(..., model_runtime_factory: Callable[[], ModelRuntime] | None = None)`. The default calls `build_model_runtime(_settings, environ=os.environ)`.
    - `_SessionState` gains `runtime: ModelRuntime | None = None`, created lazily on the session's first `POST /chat`. `_create_session(sid, store=, clock=)` keeps its signature.
    - Remove the per-request `Anthropic()`.
- **Failing tests first:**
  - `test_composition.py`:
    - default settings with an environ that has **no** `ANTHROPIC_API_KEY` give a `ClaudeAgentSdkRuntime` pinned to `MODEL_ID` and `SYSTEM_PROMPT`, with no error and no I/O;
    - `api` gives an `AnthropicApiRuntime`;
    - the key-present warning fires in `sdk` mode only, without the value.
  - `test_web_model_runtime.py`:
    - two `POST /chat` calls in one session reuse one runtime instance, and two sessions get two instances;
    - **event-loop check:** using `httpx.AsyncClient(transport=ASGITransport(app))`, a fake runtime parks on an `asyncio.Event` inside `POST /chat`'s background turn. While it is parked, `GET /sessions/{id}/log` returns 200. Then the event is released and an `agent_reply` is published.
  - `test_import_boundaries.py`: a runtime constructed outside `composition.py` fails the check.

### 6. Scenario runner on the port, plus gate parity on both runtimes

- **Files:** `src/agentic_cab/scenarios/runner.py`, new `tests/unit/test_model_runtime_gate_parity.py`. Injection-line updates in `test_cost_conservation.py`, `test_cost_ledger_end_to_end.py`, `test_runner_geocode_cache_path.py`, `test_scenario_runner_meter_identity.py`, `test_scenario_runner_session_cost_failure.py` and `test_scenario_runner_turn_ids.py`.
- **Change:** `run_scenario(..., model_runtime: ModelRuntime | None = None)`. The default calls `build_model_runtime(RuntimeSettings.from_env(os.environ), environ=os.environ)`. Drop `Anthropic`. The `finally` order stays the same: `emit_session_cost`, then `aclose`.
- **Failing test first:** `test_model_runtime_gate_parity.py`, parametrized over runtime ∈ {`api` via `api_runtime(stub)`, `sdk` via `FakeAgentSdk`}.
  - For `scenarios/01_happy_path.yaml`, `04_surge_on_confirm.yaml` and `05_cancellation.yaml`: load the YAML, keep its `clock`, `sim`, `confirmation` and `invariants`, and swap in a scripted tool sequence. That sequence is geocode A → geocode B → discover → prepare → confirm, plus cancel for 05. Use the `seed_geocode_fixtures` helper. Then:
    - `scenarios.invariants.evaluate(rows, scn["invariants"])` is all PASS;
    - the normalized action logs (volatile ids stripped, as in `test_repl_web_parity._normalize_row`) are equal across the two runtimes.
  - **Decline then retry:** the scripted channel declines, then approves. The channel is called twice, and exactly one `executed` row appears.
  - **Replay:** confirm is called twice with the same intent. The channel is called once, and the second call gives `duplicate_intent` or `replayed=true`.
  - It fails first because `run_scenario` has no `model_runtime` keyword.

### 7. Docs

- **Files:** `README.md`, `docs/ARCHITECTURE.md`, `Makefile` (the `link-env` hint text only), `tests/unit/test_runtime_config_surface.py`.
- **Change:**
  - **README:**
    - The quickstart and TL;DR say it runs on **your own Claude Code login (personal use)** by default, or on an **API key** with `AGENTIC_CAB_MODEL_RUNTIME=api`. The key setup becomes optional.
    - The stack line mentions the Agent SDK.
    - Add a note on Claude Code's own session transcript, kept outside the repo.
  - **`docs/ARCHITECTURE.md`:**
    - Add a `ModelRuntime` row to the Ports table, with both implementations.
    - In the layer text, say the agent drives the model through the port.
    - Add the runtime choice to "Runtime topology".
    - In "What the cost fields mean", add that SDK usage is per turn.
    - Name `build_model_runtime` in the settings bullet.
  - **Makefile:** the `link-env` message says the key is optional and needed only for `api`. No recipe or target changes.
- **Failing test first:** `test_runtime_config_surface.py::test_readme_documents_model_runtime`. The README must contain `Claude Code login`, `personal use`, `API key` and `AGENTIC_CAB_MODEL_RUNTIME`.

risk: gate idempotency concurrency
- **gate:** the gated handlers are now also called through a new in-process MCP path.
- **idempotency:** an SDK-originated retry of `confirm_booking` must fall into `claim_or_recall` replay.
- **concurrency:** this covers the web event loop, the per-session runtime lifetime, and the SDK runtime's `resume` state, which is serialized by a per-instance lock.
- **Fingerprint and re-quote** code is untouched.
- **Manual check to note in the PR:** a slow human at the gate must not hit an SDK or MCP tool-call timeout before the channel resolves.

## Out of scope

- Changing tool bodies, gate, fingerprint, re-quote or idempotency logic, or any `CLAUDE.md` invariant wording. Invariant 15's "`ANTHROPIC_API_KEY` … lives only in .env" remains true for `api` mode.
- Changing hooks, `make verify`, CI or the `.claude/settings.json` deny list.
- Re-rendering committed transcripts. The next `make transcripts` will use the default `sdk` runtime.
- Editing the `docs/PHASES.md` DoD line that mentions `ANTHROPIC_API_KEY`. That file is a static contract; this can be a follow-up in `docs/FOLLOWUPS.md` if wanted.
- Per-call (rather than per-turn) SDK usage, and real subscription billing in the cost ledger.
- Removing `ANTHROPIC_API_KEY` from the SDK child process's environment. The plan warns instead.
- Fixing intra-session turn interleaving in the web meter (already in `docs/FOLLOWUPS.md`). The SDK lock serializes only that runtime's model turns.
- Streaming tokens to the browser, retries, and a `can_use_tool` permission callback.
- Moving `web/app.py`'s per-request store or log construction into composition.

## Self-check

Every criterion maps to a task:

- **Criterion 1** (port, two adapters, env selection) → Tasks 1, 2, 3, 4 and 5. That covers `RuntimeSettings`, the `ModelRuntime` Protocol, the `AsyncAnthropic` adapter, the SDK adapter, and `build_model_runtime` with the tests that only composition constructs runtimes.
- **Criterion 2** (no key plus logged-in Claude Code; `make repl` completes discover → prepare → confirm) **can only be verified manually**, because it needs a live login. CI-safe evidence:
  - Task 5 proves the default runtime is `sdk` and builds with no `ANTHROPIC_API_KEY` in the environ.
  - Tasks 4 and 6 prove the SDK path drives geocode → discover → prepare → confirm through the real catalog handlers and the real scripted gate, with the YAML invariants passing.
  - The PR records one manual `make repl` run with the key unset (`env -u ANTHROPIC_API_KEY make repl`), quoting the `model_runtime.turn` log lines and the session's four-row `confirm_booking` action log.
- **Criterion 3** (custom system prompt, built-ins off, catalog-only tools, pinned model) → Task 4's options and tool-set assertions. The **~2× per-turn input-token bound is manual only**. Both runtimes log `model_runtime.turn` with total input tokens (input plus cache read and cache write). The PR compares one identical first turn on `sdk` vs `api` and records the ratio. CI only proves that the inputs that would inflate tokens are absent: the preset prompt, built-in tools and filesystem settings.
- **Criterion 4** (gate, fingerprint, re-quote and idempotency unchanged on both runtimes) → Task 6. It runs scenario invariants 01, 04 and 05, the decline-then-retry case, the no-re-prompt replay case, and a cross-runtime action-log equality check. The existing gate, parity and meter-identity suites stay green with assertions unchanged.
- **Criterion 5** (no model call blocks the web event loop) → Task 3 (the awaited async model call, plus the ban on importing the sync `Anthropic` client), Task 4 (the SDK `query` is async) and Task 5 (an ASGI test serving a route while a turn is parked).
- **Criterion 6** (README states Claude Code login for personal use, or an API key) → Task 7 and its README test.
