# Plan: `ModelRuntime` port, Claude subscription by default, API key optional (#30)

> **7 tasks.** No gate, hook, CI or `CLAUDE.md` invariant change is needed.
>
> **Dependency.** `claude-agent-sdk` is **not** in `pyproject.toml` or `uv.lock` today; the only model dependency is `anthropic>=0.40`, locked at 0.103.1. Task 4 adds it with `uv add "claude-agent-sdk>=0.2.189,<0.3"` and commits `uv.lock`. It resolves per the 0.2.189 wheel metadata: Python >=3.10, plus `anyio>=4`, `jsonschema>=4.20` and `mcp>=1.23,<3`. Those fit the current lock (pydantic 2.13.4, anyio 4.16.0, sse-starlette 3.4.4, starlette 1.10.0). `mcp` is new to the lock. The new packages also go through the existing `scripts/audit_deps.py` (pip-audit) check.
>
> **Test churn to flag for review.** Today 11 test files patch the sync `Anthropic` class by its import path: `agentic_cab.composition.Anthropic`, `agentic_cab.scenarios.runner.Anthropic`, or the `model_client_factory=` keyword of `create_app` / `build_web_dependencies`. Those injection points go away. A shared helper replaces them. Only the injection lines change, with two exceptions where the assertion itself must change, because "one shared model client" becomes "one shared runtime source, one runtime per session":
> - `test_web_app_routes.py::test_turns_of_every_session_share_one_store_geocoder_and_model_client`
> - `test_composition.py`'s `model_client.close` checks
>
> The spies on `agentic_cab.{agent.chat,scenarios.runner,web.app}.run_turn` keep working, because `agent/loop.py::run_turn` stays as a thin delegate.

## Goal

Make the model "brain" a swappable adapter behind a `ModelRuntime` port, the same way the ride platform is.

- **`sdk` (default):** `ClaudeAgentSdkRuntime` drives the user's own Claude Code login through the Agent SDK, so `make repl`, `make web` and scenarios run without `ANTHROPIC_API_KEY`.
- **`api` (opt-in):** `AnthropicApiRuntime` is today's tool-use loop, moved onto `AsyncAnthropic`.
- **Selection and wiring:** `AGENTIC_CAB_MODEL_RUNTIME` chooses the runtime. Runtimes are built only in the composition root.
- **Unchanged:** tool bodies, the confirmation gate, fingerprint, re-quote, idempotency and action-log rows.
- **Tool exceptions:** both runtimes handle them the same way. The API runtime's behavior is the contract (see Task 3).

## Acceptance criteria

- `ModelRuntime` port in `core/ports.py`; adapters `ClaudeAgentSdkRuntime` (default) and `AnthropicApiRuntime` (today's loop on `AsyncAnthropic`), selected by `AGENTIC_CAB_MODEL_RUNTIME=sdk|api`.
- SDK runtime options are pinned by a unit test: a custom system prompt replaces the Claude Code default, built-in tools are disabled (`tools=[]`), only catalog tools are callable (`allowed_tools=["mcp__cab__*"]`), `setting_sources=[]`, and the model comes from `core/constants.py`.
- Both runtimes handle a tool exception the same way (the SDK runtime matches the API runtime's behavior), with a test on each.
- Confirmation gate, fingerprint, re-quote and idempotency behavior are unchanged: the gated-action scenario invariants pass on both runtimes, and the runtime parity tests include scenario 06.
- No model call blocks the web event loop.
- README states it runs on your own Claude Code login (personal use) or an API key.

## Invariants touched

- **1. Layer direction.**
  - `ModelRuntime` and a `ToolCallable` alias live in [`core/ports.py`](../../src/agentic_cab/core/ports.py), typed only with core types. `tools/catalog.py::ToolHandler` becomes an alias of `ToolCallable`.
  - Both adapters live in `src/agentic_cab/adapters/model_runtime/`. Adapters import nothing from `agent/`, so `SYSTEM_PROMPT` and `MODEL_ID` are passed into their constructors by `composition.py`.
  - `agent/loop.py` and `agent/chat.py` stop importing `anthropic` (both do today, at lines 9 and 19).
  - [`tests/unit/test_import_boundaries.py`](../../tests/unit/test_import_boundaries.py) gains three checks:
    - `agent/` imports neither `anthropic` nor `claude_agent_sdk`;
    - `adapters/` imports no `agentic_cab.agent`, `agentic_cab.tools` or shell module;
    - `AnthropicApiRuntime`, `ClaudeAgentSdkRuntime` and `AsyncAnthropic` join `_COMPOSED_ADAPTERS`.
- **2. Structural gate.**
  - The SDK runtime exposes each catalog handler as an in-process MCP tool that calls the **same** closure returned by `catalog.build_handlers`. `confirm_booking` and `cancel_booking` therefore still reach their `ConfirmationChannel` only through the catalog.
  - `tools=[]`, `allowed_tools` and `setting_sources=[]` only limit which tools exist. They never stand in for the y/n decision.
  - No `confirmed` parameter appears anywhere.
  - The CLI channel still reads `/dev/tty`. The SDK child process talks over pipes, not the terminal.
- **3, 4, 5. Fingerprint, re-quote, idempotency.** Code is untouched. Task 6 runs every scenario's YAML invariants on both runtimes, including 06 (cross-session dedup and the nonce override) and 04 (price change on re-quote).
- **6. Action-log rows.**
  - Rows are still emitted only by tool handlers.
  - The SDK runtime records one `LLMCall` per distinct assistant `message_id`, from `AssistantMessage.usage`. That is per model call, like the API path, so the outcome rows' `llm_calls_since_last_action` match across runtimes apart from the `provider` string.
  - `session_cost` and `session_seal` ordering is unchanged at all three session ends.
- **8. PII.** The `model_runtime.turn` structlog event carries only the runtime name and token counts. The README notes that Claude Code keeps its own transcript in the user's Claude Code config dir, outside the repo.
- **9. Determinism.** Both runtimes use `core/constants.py::MODEL_ID`, and neither sends `temperature`.
- **10. Money.** SDK cost comes from `core/pricing.py::price_call` as integer microcents. The SDK's float `total_cost_usd` is never read.
- **14.** structlog only.
- **15. Secrets.**
  - No key is needed by default, and tests need no key and no login.
  - In `sdk` mode, composition logs `model_runtime.sdk.api_key_present`, recording only that the variable exists, never its value. The reason: Claude Code bills an exported key instead of the subscription.

## Tasks

### 1. Runtime selection setting
- **Files:** [`core/settings.py`](../../src/agentic_cab/core/settings.py), `.env.example`, `tests/unit/test_runtime_settings.py`, `tests/unit/test_runtime_config_surface.py`.
- **Change:**
  - Add `MODEL_RUNTIME_ENV = "AGENTIC_CAB_MODEL_RUNTIME"` and `RuntimeSettings.model_runtime: Literal["sdk", "api"] = "sdk"`. Giving it a default means no direct `RuntimeSettings(...)` call needs to change.
  - `from_env`: unset or blank means `"sdk"`; any other value raises `ValueError` naming the variable.
  - Add the variable to the module docstring table.
  - `.env.example`: add `# AGENTIC_CAB_MODEL_RUNTIME=sdk`. The `ANTHROPIC_API_KEY` header changes from "Required" to "Optional: only for AGENTIC_CAB_MODEL_RUNTIME=api".
- **Failing tests first:**
  - The default is `sdk`, `api` is accepted, `"  "` falls back to the default, and `"gpt"` raises.
  - Add `"AGENTIC_CAB_MODEL_RUNTIME": "sdk"` to `_VARS` in `test_runtime_config_surface.py`.

### 2. `ModelRuntime` port and the agent seam
- **Files:** `core/ports.py`, `tools/catalog.py` (alias only), `agent/loop.py`, `agent/chat.py`, `tests/unit/test_import_boundaries.py`, new `tests/unit/test_model_runtime_port.py`.
- **Change:**
  - Add a `@runtime_checkable` Protocol `ModelRuntime` with `async def run_turn(self, *, user_message: str, history: list[dict[str, Any]], tools: list[dict[str, Any]], handlers: Mapping[str, ToolCallable], meter: CostMeter, clock: Clock) -> tuple[str, list[dict[str, Any]]]`.
  - Its docstring states the tool-exception contract from Task 3.
  - `agent/loop.py::run_turn(runtime: ModelRuntime, *, ...)` becomes a pure delegate: same keywords, same return value.
  - `agent/chat.py::repl_loop` takes `runtime: ModelRuntime` instead of `client: Anthropic`.
- **Failing tests first:**
  - A fake runtime satisfies `isinstance(fake, ModelRuntime)`.
  - `agent.loop.run_turn` forwards every keyword unchanged and returns the fake's tuple as is.
  - New boundary rule: `agent/*` imports neither `anthropic` nor `claude_agent_sdk`. This fails today on `agent/loop.py:9` and `agent/chat.py:19`.

### 3. `AnthropicApiRuntime` on `AsyncAnthropic`, and the tool-exception contract
- **Files:**
  - new `src/agentic_cab/adapters/model_runtime/{__init__,anthropic_api}.py`
  - new `tests/_model_fakes.py`
  - `tests/unit/test_agent_loop_cost.py`
  - new `tests/unit/test_model_runtime_tool_errors.py`
  - `tests/unit/test_import_boundaries.py`
- **Change:**
  - Move today's loop body into `AnthropicApiRuntime(client: AsyncAnthropic, *, model, system_prompt, max_tokens)`. The only behavior change is `await client.messages.create(...)`. Everything else stays: defensive usage reads, recording the call before the `stop_reason` branch, `json.dumps(result, default=str)` tool results, `provider="anthropic"`.
  - Log `model_runtime.turn`.
  - `tests/_model_fakes.py` holds `ScriptedBrain`. Given the conversation so far (the user message plus prior tool results), it returns either the next tool calls or the final text, with a fixed usage per step. It also holds `FakeAsyncAnthropic`, which serves a `ScriptedBrain` as `messages.create` responses.
  - Task 4 drives the SDK fake from the same brain; Task 6 depends on that.
- **Tool-exception contract.** Today's API behavior becomes the contract for both runtimes. When a catalog handler raises:
  - (a) `run_turn` raises that same exception object;
  - (b) no other handler runs in that turn: the remaining `tool_use` blocks of the response are skipped;
  - (c) the model is not called again in that turn, so no `tool_result` for the failed call reaches it;
  - (d) no history is returned, so the caller keeps its previous history (the REPL prints the error and continues, the web publishes the `error` event, the scenario runner aborts through its `finally`);
  - (e) model calls made before the failure stay recorded on the meter.
- **Failing tests first:**
  - `test_agent_loop_cost.py`, retargeted onto `AnthropicApiRuntime(FakeAsyncAnthropic(...))`. Assertions are unchanged. It fails first on import.
  - `test_model_runtime_tool_errors.py::test_api_handler_exception_ends_turn`. The brain issues `geocode_address` then `discover_options` in one response. The geocode handler raises `RuntimeError("boom")`. The test checks:
    - `pytest.raises` catches that exact instance;
    - the discover spy was never called;
    - `create` was called exactly once;
    - the meter holds one `LLMCall`.
  - `test_api_runtime_does_not_block_the_loop`: the fake `create` is `async` and awaits an `asyncio.Event` that only a sibling task sets. The turn finishes only if the loop stays free while the call is pending.
  - Boundary test: nothing in `src/` imports the sync `anthropic.Anthropic`.

### 4. `ClaudeAgentSdkRuntime` (adds the dependency)
- **Files:**
  - `pyproject.toml` and `uv.lock`, via `uv add`
  - new `src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`
  - new `tests/_fake_claude_cli.py`
  - new `tests/unit/test_claude_agent_sdk_runtime.py`
  - `tests/unit/test_model_runtime_tool_errors.py`
- **Constructor:** `ClaudeAgentSdkRuntime(*, model, system_prompt, transport_factory: Callable[[ClaudeAgentOptions], Transport] | None = None)`.
  - `None` means the SDK's default subprocess transport.
  - Construction does no I/O: no subprocess and no auth check.
  - There is one instance per session.
- **Change.** Each `run_turn`, under a per-instance `asyncio.Lock`:
  1. Build one `@tool(name, description, input_schema)` wrapper per entry in `tools`. Each wrapper looks up `handlers[name]`, awaits it with `args`, and returns `{"content": [{"type": "text", "text": json.dumps(result, default=str)}]}`, which is byte-identical to the API path's `tool_result` content. Then `create_sdk_mcp_server("cab", tools=wrappers)`.
  2. Call `claude_agent_sdk.query(prompt=user_message, options=..., transport=...)` with these options:
     - `system_prompt=system_prompt`, a plain `str` rather than the preset, so it replaces the Claude Code default;
     - `tools=[]`;
     - `allowed_tools=["mcp__cab__*"]`;
     - `setting_sources=[]`;
     - `mcp_servers={"cab": server}`;
     - `model=model`;
     - `resume=<last committed SDK session id>` and `fork_session=True`.
  3. **Tool exceptions.** The SDK's real wrapper (`create_sdk_mcp_server`'s `run_tool`) catches `Exception` and turns it into an `isError` result that goes back to the model. To meet the contract, our wrapper catches the handler's exception itself, stores it on the turn's state, sets an abort event and then **parks** (awaits an event that is never set). It never returns, so no result for the failed call reaches the CLI or the model. Any later wrapper call in the turn sees the stored error and parks without calling its handler.

     The consumer loop races `anext(messages)` against the abort event. On abort it runs `await messages.aclose()`, which tears down the query and its transport, cancels the parked wrapper and ends the CLI child process. It then re-raises the stored exception.
  4. **Schema-invalid arguments.** The SDK's jsonschema check rejects these before our wrapper runs. If a `UserMessage` carries `ToolResultBlock(is_error=True)` for a call our wrapper never received, the runtime aborts the same way and raises `ToolCallRejected(tool_name)`. Both runtimes then end the turn with an exception (the API path raises a pydantic `ValidationError` from the handler).
  5. **Session pointer.** It advances to the new `ResultMessage.session_id` only when a turn succeeds. On an exception it is left alone. Because each turn forks, the failed turn is invisible on the next one, just as the API path keeps the old history.
  6. **Metering.** One `LLMCall` per distinct `AssistantMessage.message_id`: the last usage seen for that id, priced with `price_call`, cache fields defaulting to 0, `provider="claude-agent-sdk"`. Latency is measured from the previous message boundary with `clock.monotonic_ns`. Pending calls are flushed on `ResultMessage` and on abort.
  7. **History.** SDK messages are translated into the same Anthropic-shaped history the API path builds: assistant `text`/`tool_use` blocks with the `mcp__cab__` prefix stripped, followed by user `tool_result` blocks. The method returns `[*history, user_turn, *new]`.
  8. Log `model_runtime.turn`.
- **Test fake: `tests/_fake_claude_cli.py::FakeClaudeCli`.** It subclasses the SDK's public `claude_agent_sdk.Transport` and plays the **CLI side** of the stream-json control protocol, driven by a `ScriptedBrain`:
  - it answers `initialize`;
  - it reads the user prompt;
  - for each scripted tool call it emits an `assistant` message (`tool_use` plus usage and `message_id`), then sends a `control_request` of subtype `mcp_message` carrying the MCP `initialize` handshake and a JSON-RPC `tools/call` to server `cab`;
  - it waits for the `control_response` and emits the matching `user` `tool_result` message;
  - it ends with a `result` message (`session_id`, usage).

  Tool calls therefore go through the **real** `query()` control loop, the real SDK MCP bridge and the real `create_sdk_mcp_server` `run_tool`, including its jsonschema check and its exception-to-`isError` mapping. No subprocess, no network, no login.
- **Failing tests first:**
  - **Options pinned:** the `ClaudeAgentOptions` the transport factory receives has:
    - `system_prompt == SYSTEM_PROMPT` and `isinstance(..., str)`;
    - `tools == []`;
    - `allowed_tools == ["mcp__cab__*"]`;
    - `setting_sources == []`;
    - `set(mcp_servers) == {"cab"}`, with `mcp_servers["cab"]["type"] == "sdk"`;
    - `model == MODEL_ID`;
    - `fork_session is True`.
  - **Tool set:** an MCP `tools/list` sent by `FakeClaudeCli` returns exactly the `tools/catalog.py` names.
  - **`test_sdk_handler_exception_ends_turn`:** the same brain and handlers as the API test. It checks:
    - the same `RuntimeError` instance is raised;
    - `FakeClaudeCli` never received a `control_response` for that `tools/call`, and the transport was closed;
    - the discover spy was never called;
    - the meter holds one `LLMCall`;
    - the next `run_turn` passes the **pre-failure** `resume` id.

    The test fails against a naive wrapper that lets the exception reach the SDK, because the real `run_tool` would then send `isError` back and the turn would continue.
  - **`test_sdk_invalid_args_end_turn`:** missing required args make the SDK reject the call, and the runtime raises `ToolCallRejected` without running any handler.
  - **Parity of payloads:** the tool-result text and the returned history (ids normalized) equal the API runtime's for one scripted geocode → discover → prepare turn.
  - **Metering:** one `LLMCall` per `message_id`. A `message_id` split across two `AssistantMessage`s is recorded once.
  - **Lazy and serialized:** nothing is called until `run_turn`, and two concurrent turns on one instance run one after the other.

### 5. Composition, REPL and web on the port
- **Files:**
  - [`composition.py`](../../src/agentic_cab/composition.py)
  - [`web/app.py`](../../src/agentic_cab/web/app.py)
  - `tests/unit/test_composition.py`
  - new `tests/unit/test_web_model_runtime.py`
  - injection-line updates in `test_chat_repl.py`, `test_chat_history_redaction.py`, `test_web_app_routes.py` and `test_web_origin.py`
- **Change:**
  - **Composition:**
    - Add `ModelRuntimes(new: Callable[[], ModelRuntime], aclose: Callable[[], Awaitable[None]])` and `build_model_runtimes(settings, *, environ)`.
      - `sdk`: `new` builds `ClaudeAgentSdkRuntime(model=MODEL_ID, system_prompt=SYSTEM_PROMPT)`, `aclose` is a no-op, and it logs `model_runtime.sdk.api_key_present` when the key is in `environ`.
      - `api`: one shared `AsyncAnthropic()`. `new` builds `AnthropicApiRuntime(client, model=MODEL_ID, system_prompt=SYSTEM_PROMPT, max_tokens=AGENT_MAX_TOKENS)`, and `aclose` awaits `client.close()`.
    - `run_repl(..., model_runtimes: ModelRuntimes | None = None)` passes `.new()` to `repl_loop` and closes it in `finally` after the seal.
    - `WebDependencies.model_client` becomes `model_runtimes`, closed in `aclose` with the same log-and-continue pattern. `build_web_dependencies(model_client_factory=)` becomes `model_runtimes_factory=`.
    - `new_web_session_adapters` gains `model_runtime`.
    - Remove `from anthropic import Anthropic`.
  - **Web:**
    - `_SessionState.model_runtime` is set in `_create_session`.
    - `POST /chat` calls `run_turn(state.model_runtime, ...)` in its existing background task.
    - The `create_app(model_client_factory=)` keyword becomes `model_runtimes_factory=`.
- **Failing tests first:**
  - `test_composition.py`:
    - default settings with an environ **without** `ANTHROPIC_API_KEY` build a `ClaudeAgentSdkRuntime` (no error, no I/O);
    - `api` builds an `AnthropicApiRuntime`;
    - the key-present event fires only in `sdk` mode and never carries the value;
    - `aclose` awaits the async client's close.
  - `test_web_model_runtime.py`:
    - two `POST /chat` calls in one session reuse one runtime, and two sessions get two;
    - **event-loop check:** using `httpx.AsyncClient(transport=ASGITransport(app))`, a fake runtime parks on an `asyncio.Event` inside the chat turn. While it is parked, `GET /sessions/{id}/log` returns 200. After the event is released, an `agent_reply` is published.
  - Boundary test: a runtime constructed outside `composition.py` fails.

### 6. Scenario runner on the port, plus gate parity on both runtimes
- **Files:**
  - [`scenarios/runner.py`](../../src/agentic_cab/scenarios/runner.py)
  - new `tests/_action_log_normalize.py`, which moves `_normalize_row` / `_normalize_log` out of `tests/scenarios/test_repl_web_parity.py` (that test then imports it)
  - new `tests/_scripted_brains.py`
  - new `tests/unit/test_model_runtime_gate_parity.py`
  - injection-line updates in `test_cost_conservation.py`, `test_cost_ledger_end_to_end.py`, `test_runner_geocode_cache_path.py`, `test_scenario_runner_meter_identity.py`, `test_scenario_runner_session_cost_failure.py` and `test_scenario_runner_turn_ids.py`
- **Change:**
  - `run_scenario(..., model_runtime: ModelRuntime | None = None)`. The default is `build_model_runtimes(RuntimeSettings.from_env(os.environ), environ=os.environ).new()`.
  - Drop the `Anthropic` import. The `finally` order (`emit_session_cost`, `emit_session_seal`, then the HTTP close) is unchanged.
- **Scripted brains.** `tests/_scripted_brains.py` holds one `ScriptedBrain` per YAML under `scenarios/` (01–08). Each plays that scenario's `user_turns` with real tool calls, reading ids from earlier tool results. Examples:
  - **06:** geocode → discover → prepare → confirm (confirmed), then prepare → confirm with no nonce (`duplicate_intent`), then confirm with `intent_override_nonce` (confirmed).
  - **04:** confirm returns `price_changed`.
  - **05 and 07:** a cancel after the confirm, with 07 tracking first.
- **Failing test first:** `test_model_runtime_gate_parity.py`, parametrized over scenario × runtime ∈ {`api` via `FakeAsyncAnthropic`, `sdk` via `ClaudeAgentSdkRuntime(transport_factory=FakeClaudeCli)`}, both driven by the same brain.
  - `run_scenario(path, data_dir=tmp, log_dir=tmp, model_runtime=rt)` runs with the runner's `httpx.AsyncClient` patched to an `httpx.MockTransport` that raises on any request, so geocoding uses only `fixtures/geocode`.
  - `scenarios.invariants.evaluate(rows, scn["invariants"])` must be all PASS on both runtimes.
  - The normalized action logs (also stripping `provider` inside `llm_calls_since_last_action`) must be equal across the two runtimes.
  - A guard test asserts the parametrized set equals the `scenarios/*.yaml` glob and contains `06_cross_session_dedup`, so 06 cannot silently drop out.
  - It fails first because `run_scenario` has no `model_runtime` keyword.

### 7. Docs
- **Files:** `README.md`, `docs/ARCHITECTURE.md`, `Makefile` (the `link-env` hint text only), `tests/unit/test_runtime_config_surface.py`.
- **Change:**
  - **README:**
    - The TL;DR and Quickstart say it runs by default on **your own Claude Code login (personal use)**, or on an **API key** with `AGENTIC_CAB_MODEL_RUNTIME=api`. The key step becomes optional.
    - The stack line mentions the Agent SDK.
    - Add a note that Claude Code keeps its own session transcript outside the repo.
  - **ARCHITECTURE:**
    - Add a `ModelRuntime` row to the Ports table, listing both implementations.
    - The layer text says the agent drives the model through the port.
    - Add the runtime choice to "Runtime topology".
    - "What the cost fields mean" covers the SDK `provider` value and the notional, API-priced cost.
    - Document the tool-exception contract.
  - **Makefile:** the `link-env` error text says the key is optional and needed only for `api`.
- **Failing test first:** `test_readme_documents_model_runtime`. The README must contain `Claude Code login`, `personal use`, `API key` and `AGENTIC_CAB_MODEL_RUNTIME`.

risk: gate idempotency concurrency
- **gate:** the gated handlers are now also reached through an in-process MCP path, and a gated call that raises must not be reported back to the model as an `isError` result (Tasks 3, 4).
- **idempotency:** if a turn is aborted and retried with the same intent, `claim_or_recall` must replay it. Scenario 06 covers this on both runtimes (Task 6).
- **concurrency:**
  - the web event loop;
  - the per-session runtime lifetime;
  - SDK `resume` state, serialized by a per-instance lock;
  - abort and cancellation of a parked MCP tool call.
- **Unchanged:** fingerprint and re-quote code. A slow human at the gate against the Claude Code MCP tool-call timeout is noted for the #124 live run.

## Out of scope

- **Moved to #124 for the maintainer:**
  - a live `make repl` discover → prepare → confirm flow on a Claude Code login with no `ANTHROPIC_API_KEY`;
  - measuring the ~2× per-turn input-token bound (SDK vs API path);
  - checking a slow gate against the Claude Code MCP tool timeout.
- Live-LLM `scenario`-marked tests and `make transcripts` now default to `sdk`. Re-rendering committed transcripts is not part of this issue.
- Changing tool bodies, the gate, fingerprint, re-quote or idempotency logic, or any `CLAUDE.md` invariant wording.
- Changing hooks, `make verify`, CI or the settings deny list.
- Editing the static `docs/PHASES.md` DoD line about `ANTHROPIC_API_KEY`. A follow-up in `docs/FOLLOWUPS.md` can cover it.
- Stripping `ANTHROPIC_API_KEY` from the SDK child's environment (this plan warns instead), real subscription billing in the ledger, streaming to the browser, retries, a `can_use_tool` callback, and web intra-session turn interleaving (already in FOLLOWUPS).

Self-check:
- Criterion 1 → Tasks 1, 2, 3, 4, 5.
- Criterion 2 (options pinned) → Task 4.
- Criterion 3 (tool exceptions) → Tasks 3 (API test) and 4 (SDK test through the real `create_sdk_mcp_server` path).
- Criterion 4 (gate, fingerprint, re-quote, idempotency, with scenario 06 in the parity tests) → Task 6.
- Criterion 5 (no blocking model call) → Tasks 3 and 5.
- Criterion 6 (README) → Task 7.
- Every criterion is covered.
