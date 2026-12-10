# Plan: offline replay fixtures for model calls

Issue: #32

**Note on recordings.** Under these acceptance criteria a genuine recording comes only from `make record`, which drives the default Claude Agent SDK runtime against a live model. This change is built without live model calls, so it builds and tests the whole record and replay path offline and commits **scripted seed recordings**. Each seed goes through the real recording path, but over the fake Claude Code CLI ([`tests/_fake_claude_cli.py`](../../tests/_fake_claude_cli.py)), driven by the existing per-scenario scripted brains ([`tests/_scripted_brains.py`](../../tests/_scripted_brains.py)). Each seed is marked `source: scripted-seed` in its manifest. Replacing the seeds with live recordings is filed in `docs/FOLLOWUPS.md`: a maintainer runs `make record SCENARIO=<name>` with a Claude Code login. Every acceptance criterion is otherwise met. No gate, hook or invariant change is needed beyond what the issue asks for (`scripts/check_secrets.py` gains PII patterns, which the criteria require).

## Goal

Make every scenario under `scenarios/` run end-to-end without a model, a key or quota. A `ReplayRuntime` adapter on the `ModelRuntime` port plays recorded turns from `fixtures/model/<scenario>/`. A `RecordingRuntime` decorator, used by `make record`, produces those recordings from the default runtime.

Recordings are taken at the port boundary, not at the wire format:

- user message, tool calls and inputs, tool results, final text, and per-call usage
- **no** SDK session ids, message ids, config paths or transport frames

Replay calls the real catalog handlers, so the gate, fingerprint, re-quote, idempotency and action log all run for real.

**How mismatches are caught:**

- A manifest pins `MODEL_ID`, `sha256(SYSTEM_PROMPT)`, `sha256(canonical_json(tool_defs()))` and `sha256` of the scenario's `user_turns`. Any drift raises `ReplayMismatch`.
- Each turn checks its user message. Each replayed tool result is compared with the recorded one after ID aliasing.

**ID aliasing:** ULID-shaped strings in tool results (draft, geocode and action ids) are recorded as `@id:N` in first-seen order. Tool inputs use the same map. At replay the map is rebuilt from the actual results, so random ULIDs never make a recording stale.

**No live fallback:** `ReplayRuntime` takes no inner runtime at all.

## Acceptance criteria

- A `ReplayRuntime` adapter serves recorded model turns from `fixtures/model/<scenario>/`; a missing or mismatched recording fails loudly (no silent live fallback).
- `make test` runs every scenario offline by default; CI runs them.
- `make record SCENARIO=<name>` re-records via the default runtime; recordings contain no secrets or PII (checked by `scripts/check_secrets.py`).
- `docs/` explains when to re-record (model pin change, prompt change, tool schema change).

## Invariants touched

- **1 (layer direction):** `replay.py`, `recording.py` and `replay_format.py` live in `src/agentic_cab/adapters/model_runtime/` and import only `core/`. Only `composition.py` and `__main__.py` build them. `agent/` still sees only the port. Extend `tests/unit/test_import_boundaries.py` to cover the new modules.
- **2 (structural gate):** replay only calls the catalog handler for each recorded tool name, the same closures the live runtimes use. In scenarios the `ScriptedConfirmationChannel` still owns y/n. A recording holds model tool inputs only, never a channel decision, and replay never makes up an approval. A test checks that a recorded `confirm_booking` whose channel script declines produces a declined outcome.
- **3, 4, 5 (fingerprint, re-quote, idempotency):** unchanged. Replay exercises them through the real handlers. Idempotency keys are sha256 values derived from intent, so they replay as they are. Only ULIDs are aliased.
- **6 (four-row action log):** unchanged. Replay records the recorded `LLMCall`s on the meter before the tools they asked for, in the same order as the live runtimes. Outcome rows and `session_cost` rows therefore keep the same shape.
- **8 (PII at the log boundary) and 15 (public repo):** recordings are a new published artifact. The recorder stores port-level data only. It runs the `check_secrets.py` scan, extended with PII patterns (email, phone, home-directory paths), over the output and refuses to write if anything matches. The pre-commit hook already runs the same scan.
- **9 (determinism):** the scenario suite becomes fully deterministic under replay. The invariant text stays as it is: live runs still vary. The docs explain the replay path.
- **11 (ULIDs):** IDs stay ULIDs at runtime. Only the recording stores aliases.
- **13 and 14:** no `TODO`. No `print()` outside `__main__.py` and `scripts/`.

## Tasks

1. **Recording format, aliasing and loader.** Files: `src/agentic_cab/adapters/model_runtime/replay_format.py`.
   - Manifest dataclass.
   - Turn records: user message, steps of `{tool_calls:[{name,input}], results}` or final text, plus usage per step.
   - `IdAliaser`, deterministic tool-use ids, and JSON read/write with sorted keys.
   - *Failing test first:* `tests/unit/test_model_replay_format.py`. Round-trips a turn. Checks that ULIDs in results get aliases and that inputs reuse them. Checks that the manifest hashes change when the system prompt, tool defs or model id change.
2. **`ReplayRuntime` adapter.** Files: `src/agentic_cab/adapters/model_runtime/replay.py`.
   - `ReplayRuntime(recording_dir, model, system_prompt, tools)`.
   - Raises `ReplayFixtureMissing`, naming the `make record` command, when the directory is missing.
   - Raises `ReplayMismatch` for: manifest drift, user-message drift, tool-result drift, or more turns than recorded.
   - Has `assert_exhausted()`. `close()` never raises.
   - Rebuilds history in Anthropic message shape.
   - *Failing test first:* `tests/unit/test_replay_runtime.py`. Covers each failure mode, plus the port's tool-exception contract (a) to (e) when a handler raises, plus meter ordering. Also checks that the constructor accepts no fallback runtime.
3. **`RecordingRuntime` decorator.** Files: `src/agentic_cab/adapters/model_runtime/recording.py`.
   - Wraps any `ModelRuntime`. Puts a capture layer around `handlers` and `meter`, then delegates.
   - `save(dir)` writes the manifest and turns. It refuses if the secret/PII scan finds anything.
   - *Failing test first:* `tests/unit/test_model_recording_roundtrip.py`.
     - Records `ClaudeAgentSdkRuntime` over `FakeClaudeCli` and a scenario brain, then replays it with `ReplayRuntime`.
     - The normalized action logs must be equal (same normalization as `tests/unit/test_model_runtime_gate_parity.py`).
     - The recording must contain no SDK session id or message id.
4. **PII checks in `scripts/check_secrets.py`.** Files: `scripts/check_secrets.py`.
   - Add PII patterns (email, phone number, macOS and Linux home-directory paths). Apply them to `fixtures/model/**`, or to every file if there are few false positives.
   - Expose `scan_text()` so the recorder can reuse it.
   - *Failing test first:* `tests/unit/test_check_secrets.py`. A fixture-shaped file with an email or phone number fails. A clean recording passes. The existing token patterns still work.
5. **Composition, CLI and `make record`.** Files:
   - `src/agentic_cab/composition.py`: `build_replay_runtime(scenario_name, fixtures_root)` and `build_recording_runtime(inner, ...)`.
   - `src/agentic_cab/__main__.py`: a `record-scenario <name>` command. It wraps `build_model_runtimes(...).new()` (the default `sdk`) in `RecordingRuntime`, runs `run_scenario`, checks the YAML invariants and saves.
   - `src/agentic_cab/scenarios/runner.py`: optional `replay_fixtures_dir`, so the runner can build a replay runtime for `scn["name"]`.
   - `Makefile`: a `record` target that requires `SCENARIO=`.
   - *Failing test first:* `tests/unit/test_record_command.py`. Uses CliRunner with `build_model_runtimes` patched to the fake CLI. Checks that a recording is written to a tmp fixtures root, and that a missing `SCENARIO` gives a usage error.
6. **Seed recordings and the offline scenario suite.** Files:
   - `fixtures/model/<scenario>/{manifest.json,turns.jsonl}` for all 8 scenarios.
   - `tests/_seed_recordings.py`: regenerates the seeds through task 5's path, over `FakeClaudeCli` and `tests/_scripted_brains.py`.
   - `tests/scenarios/test_scenario_replay.py`, parametrized over `scenarios/*.yaml` with no `scenario` marker, so `test-fast` and CI run it. It checks that each YAML's invariants pass under replay, that every scenario has a recording, and that the recording is used up.
   - A staleness test: for manifests with `source: scripted-seed`, regenerating in tmp must match the committed copy byte for byte.
   - Change `tests/scenarios/test_scenario_06_cross_session_dedup.py` to use replay.
   - *Failing test first:* `test_scenario_replay.py` fails with `ReplayFixtureMissing` before the fixtures exist.
7. **Make and CI wiring.** Files:
   - `Makefile`: a `test-scenarios` target. `make test` already runs everything, now all offline.
   - `.github/workflows/ci.yml`: a step "Scenarios (offline replay)" that runs `make test-scenarios`.
   - `pyproject.toml`: the `scenario` marker description now says offline replay by default.
   - `CLAUDE.md`: update the golden-commands list and the marker line only. The invariants stay as they are.
   - *Failing test first:* extend `tests/unit/test_pytest_config.py` so it asserts that the `test-scenarios` recipe exists and that `ci.yml` calls it.
8. **Docs.** Files:
   - `docs/MODEL_REPLAY.md` covers:
     - the recording format and the aliasing rule
     - when to re-record: model pin change, system prompt change, tool schema change; each one shows up as a named `ReplayMismatch`
     - how to run `make record`
     - that seeds are scripted
   - [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md): Scenarios row in the runtime topology table, the "Model runtime" bullet, and the invariant audit map rows for invariants 2 and 8, all linking the new doc.
   - `docs/FOLLOWUPS.md`: replace the scripted seeds with live recordings.
   - *Failing test first:* `tests/unit/test_model_replay_docs.py`. Asserts the doc names all three re-record triggers and each matching mismatch message. `scripts/check_links.py` must pass.

## risk: gate

A new adapter drives the gated handlers. The gate is unchanged, but review should confirm that replay can never stand in for a channel decision.

## Out of scope

- Making the live recordings themselves. A maintainer runs `make record` locally; this is filed in FOLLOWUPS.
- Replay for REPL or web sessions. Replay is not added as an `AGENTIC_CAB_MODEL_RUNTIME` value.
- Re-rendering `transcripts/` from replay (`render-transcripts --replay`).
- Changing the text of invariant 9.
- Fuzzy matching of drifted tool results. Any drift fails, and the fix is to re-record.

Self-check: AC1 → task 2; AC2 → tasks 6 and 7; AC3 → tasks 3, 4 and 5 (the live re-record itself is the maintainer step noted at the top); AC4 → task 8.
