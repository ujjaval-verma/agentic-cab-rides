# Model replay: offline scenario fixtures

Every scenario under [`scenarios/`](../scenarios) runs end-to-end without a model, a key or quota. `ReplayRuntime` ([`adapters/model_runtime/replay.py`](../src/agentic_cab/adapters/model_runtime/replay.py)) is a `ModelRuntime` adapter that plays the scenario's recorded model turns from `fixtures/model/<scenario>/`. `RecordingRuntime` ([`adapters/model_runtime/recording.py`](../src/agentic_cab/adapters/model_runtime/recording.py)) wraps the default runtime and makes those recordings (`make record`).

`make test`, `make test-fast`, `make test-scenarios` and CI all run the scenarios this way ([`tests/scenarios/test_scenario_replay.py`](../tests/scenarios/test_scenario_replay.py)).

## What replay does, and what it never does

For each user turn, replay goes through the recorded steps in order. For each step it:

1. records the step's model calls (`LLMCall`s) on the session's meter, so gated outcome rows and the `session_cost` row look the same as on a live run;
2. calls the **catalog handler** for each recorded tool, with the recorded input.

So the confirmation gate, the fingerprint check, the re-quote, idempotency and the action log all run for real.

A recording holds only the model's tool inputs and the results the handlers returned. It never holds a channel's y/n decision. In scenarios the `ScriptedConfirmationChannel` still decides every gated action (invariant 2). If the channel declines where the recording expected an approval, the outcome is a real decline and replay stops with a `ReplayMismatch`. It never makes up an approval.

Replay **never falls back to a live model**: `ReplayRuntime` takes no inner runtime. It is not an `AGENTIC_CAB_MODEL_RUNTIME` value, and the REPL and web never use it.

## Recording format

One directory per scenario, two files, written with sorted keys so the same run always gives the same bytes:

- `manifest.json` says what the recording was made against:
  - `model`: the pinned `MODEL_ID`;
  - `system_prompt_sha256`: sha256 of `SYSTEM_PROMPT`;
  - `tool_defs_sha256`: sha256 of the canonical JSON of the catalog's tool definitions;
  - `user_turns_sha256`: sha256 of the scenario's `user_turns`;
  - `turns`, `scenario`, `format_version`;
  - `source`: `recorded` (a live model, via `make record`) or `scripted-seed` (see below).
- `turns.jsonl` holds one line per user turn: the user message, its steps and the final text. A step is the model calls recorded before its tools ran, then each tool call as `{name, input, result}`.

Recordings are taken at the port boundary. They never store SDK session ids, message ids, tool-use ids, config paths or transport frames.

### ID aliasing

Some values in tool results are minted fresh on every run: ULIDs (draft, geocode and action ids) and sha256 hex digests (option fingerprints). These are stored as `@id:0`, `@id:1` and so on, numbered in the order they are first seen. Tool inputs and the final text reuse those aliases and never mint new ones. At replay the alias map is rebuilt from the results the handlers actually return, so fresh ids never make a recording stale. The seeded sim's option and booking ids are deterministic, so they are stored as they are.

## Failures

Each failure raises. There is no fuzzy matching: the fix is to re-record.

| Error | When |
|---|---|
| `ReplayFixtureMissing` | `fixtures/model/<scenario>/` has no recording. The message names `make record SCENARIO=<scenario>`. |
| `ReplayMismatch: ... (model pin changed)` | `MODEL_ID` differs from the manifest's `model`. |
| `ReplayMismatch: ... (system prompt changed)` | `SYSTEM_PROMPT` hashes differently. |
| `ReplayMismatch: ... (tool schema changed)` | A tool definition (name, description or args model) changed, or one was added or removed. |
| `ReplayMismatch: ... (scenario user_turns changed)` | The scenario YAML's `user_turns` changed. |
| `ReplayMismatch: user message drift at turn N` | A turn's user message differs from the recording. |
| `ReplayMismatch: tool result drift at turn N step M call K (<tool>)` | A handler returned something other than the recording (after ID aliasing). Typical causes: a change to the sim, pricing, policy, geocode fixtures or the scenario's confirmation script. |
| `ReplayMismatch: more turns than recorded` / `replayed N of M recorded turns` | The run asked for more turns than were recorded, or left some unused. |

## When to re-record

Re-record a scenario whenever one of these changes. Each one shows up as the named `ReplayMismatch` above:

- **Model pin change**: `MODEL_ID` in `core/constants.py` → `model pin changed`. Re-record every scenario.
- **System prompt change**: `agent/system_prompt.py` → `system prompt changed`. Re-record every scenario.
- **Tool schema change**: any tool's name, description or args model in `tools/` (the catalog's `tool_defs()`) → `tool schema changed`. Re-record every scenario.
- **Scenario change**: a scenario's `user_turns` → `scenario user_turns changed`. A behaviour change in the sim, policy or fixtures → `tool result drift`. Re-record the affected scenarios.

## How to re-record

```bash
make record SCENARIO=05_cancellation
```

This runs `python -m agentic_cab record-scenario <name>`. It:

1. wraps the default runtime (`AGENTIC_CAB_MODEL_RUNTIME`, `sdk` unless set; this **calls the model** on your Claude Code login) in a `RecordingRuntime`;
2. runs the scenario as usual;
3. checks the scenario's YAML invariants;
4. writes `fixtures/model/<name>/`.

It writes nothing if an invariant fails. It also writes nothing if the secret and PII scan of [`scripts/check_secrets.py`](../scripts/check_secrets.py) matches the rendered recording. That scan uses `scan_text` with the token patterns plus email, phone-number and home-directory-path patterns. The pre-commit hook runs the same scan over `fixtures/model/**` and honours no suppression there. Review the diff before committing it: a recording is published in a public repo (invariant 15).

Because the live model's sampling varies (invariant 9), a re-recorded run can take a different but still valid path. The scenario's invariants decide whether it is acceptable, not the recording.

## Scripted seeds

The recordings committed today are **scripted seeds** (`source: scripted-seed`). They were made without a live model, through the same recording path (`scenarios/runner.py::record_scenario`). The model in that path is each scenario's scripted brain ([`tests/_scripted_brains.py`](../tests/_scripted_brains.py)), played by the fake Claude Code CLI ([`tests/_fake_claude_cli.py`](../tests/_fake_claude_cli.py)) on the real `ClaudeAgentSdkRuntime`. To regenerate them after an intended change:

```bash
uv run python -m tests._seed_recordings            # every scenario
uv run python -m tests._seed_recordings 05_cancellation
```

A test regenerates each scripted seed in a temporary directory and requires it to match the committed files byte for byte, so a stale seed fails the suite. Once a maintainer replaces a seed with a live recording (`make record`), that check skips it. Replacing all seeds is tracked in [`docs/FOLLOWUPS.md`](FOLLOWUPS.md).
