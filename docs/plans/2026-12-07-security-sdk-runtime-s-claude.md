# Plan: Issue #103, delete the SDK runtime's Claude Code session transcripts when a session ends

**Scope note.** The issue asks for no gate or hook change, and this plan makes none. It does make two changes beyond what the issue spells out, and both are small:
- The `ModelRuntime` port in `core/ports.py` gets one new method, `close()`. It is synchronous and never raises.
- The invariant 8 row in `docs/ARCHITECTURE.md` gets a sentence naming an accepted exception. The invariant wording in `CLAUDE.md` does not change.

## What the installed `claude-agent-sdk` supports

- **No supported way to switch persistence off.** `ClaudeAgentOptions` has no persistence option. Passing a CLI flag through `extra_args` would also break `resume` and `fork_session`, which every turn after the first needs.
- **Moving the config dir is fragile.** Putting `CLAUDE_CONFIG_DIR` in `env=` does move the transcripts, but it also hides the user's login. The SDK's own `_internal/session_resume.py` has to copy credentials and work around a Keychain service-name suffix just to resume under a moved config dir. Too fragile to depend on.
- **`session_store=` makes it worse.** Its docstring says the CLI still writes to local disk and the store gets a second copy.
- **Deletion is supported.** `claude_agent_sdk.delete_session(session_id, directory=None)` is public. It removes `<config>/projects/*/<id>.jsonl` and the sibling `<id>/` subagent folder. With `directory=None` it searches every project dir under the config dir (`CLAUDE_CONFIG_DIR` or `~/.claude`). It raises `ValueError` if the id is not a UUID and `FileNotFoundError` if no file is found.
- **The runtime can learn every session id.** `fork_session=True` means each turn writes a new session file, and each one holds the whole conversation so far. `AssistantMessage.session_id`, `ResultMessage.session_id` and the init `SystemMessage.data["session_id"]` report every id the CLI writes, including ids from turns that fail.

**Design:** keep resume and fork as they are. Record every session id the runtime's own queries report. Delete exactly those ids when the session ends. A runtime that has been closed also deletes, when its turn ends, the files that an in-flight turn wrote after `close()`. `close()` is synchronous because web eviction (`_evict_session`) is synchronous, and `delete_session` only does local file I/O.

## Goal

On the `sdk` runtime, every Claude Code session transcript that a session's turns create is deleted when that session ends:
- REPL exit
- scenario end
- web session eviction
- web shutdown

What remains is documented as an accepted exception to invariant 8, and the README says what is kept outside the repo and how to remove it.

## Acceptance criteria

- [ ] On the `sdk` runtime, a session leaves no raw address or name text in any file the app causes to be written, or the residual store is documented in `docs/ARCHITECTURE.md` as an explicit, accepted exception to invariant 8, with a reason.
- [ ] If the SDK offers a way to turn off or redirect session persistence, the SDK runtime uses it, and a unit test asserts the option is set.
- [ ] The README states plainly what the `sdk` runtime keeps outside the repo, and how to remove it.

## Invariants touched

- **2 (structural gate):** unchanged. Tool wiring and options are untouched, and `close()` never calls a handler.
- **8 (PII redaction at the log boundary):** strengthened. The SDK runtime's transcripts, which hold raw address and name text, are hard-deleted at session end. What cannot be guaranteed gets an explicit, reasoned exception on the invariant 8 row: a hard kill before cleanup, and any other files Claude Code keeps in its own config dir.
- **9 (determinism):** preserved. The fake CLI uses deterministic UUIDs (`uuid.UUID(int=n)`), and no clock or RNG is added.
- **1 (layer direction):** preserved. Only adapters import `claude_agent_sdk`. `close()` is a port method, and `agent/`, `web/` and `scenarios/` call it through the port.

## Tasks

### 1. Fake CLI writes transcripts (test fixture only)

Files: `tests/_fake_claude_cli.py`.

- Session ids become `str(uuid.UUID(int=n))`. Nothing asserts on the old `fake-session-` text.
- Add an optional `CliLog.config_dir: Path | None`. When it is set, the fake writes on prompt receipt to `config_dir/projects/-fake-project/<session_id>.jsonl`:
  - if `options.resume` is set, first the prior session's file content (this mirrors fork),
  - then one JSON line holding the raw prompt.
- Emit an init `system` frame carrying `session_id`, as the real CLI does.
- Failing test first: in `tests/unit/test_claude_agent_sdk_runtime.py`, `test_fake_cli_writes_forked_transcripts`. Set `CLAUDE_CONFIG_DIR` to `tmp_path` with monkeypatch and run two turns. Assert two `.jsonl` files exist and both contain the first prompt. This proves the fixture reproduces the leak.

### 2. Runtime tracks the session ids it creates and deletes them in `close()`

Files: `src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`.

- Add `_Turn.session_ids: set[str]`, filled in `on_message` from:
  - assistant `session_id`,
  - result `session_id` (including error results),
  - the init system `data["session_id"]`.
- In `run_turn`'s `finally`, merge it into `self._created`, so failed and aborted turns count too.
- Add `close(self) -> None`:
  - idempotent;
  - calls `delete_session(sid)` for each id in `self._created`;
  - ignores `FileNotFoundError`;
  - logs other `OSError` or `ValueError` as `model_runtime.sdk.transcript_delete_failed`, with the runtime name and a count only (invariant 8);
  - sets `_closed`. A turn that ends after `close()` purges again in its `finally`.
- Pin in `options()` that no `session_store` is set and `env` has no `CLAUDE_CONFIG_DIR`. Update the module docstring's Session bullet.
- Failing tests first, in `tests/unit/test_claude_agent_sdk_runtime.py`:
  - `test_close_deletes_every_transcript_the_session_created`: two turns with "Pick me up at 221B Baker Street, I am Ada Lovelace", then `rt.close()`. Assert no file under the config dir (`rglob`) contains "Baker" or "Lovelace", and that resume still pointed at the turn 1 id.
  - `test_close_also_deletes_a_failed_turns_fork`: a handler raises in turn 2, then close. Assert no files remain.
  - `test_close_is_idempotent_and_never_raises`: delete a file by hand, then call `close()` twice. Assert no error.
  - Extend `test_options_are_pinned`: `opts.session_store is None` and `"CLAUDE_CONFIG_DIR" not in opts.env`. This is the "assert the option" test, and it pins the deliberate choice not to redirect.

### 3. Port method and wiring at the four session ends

Files:
- `src/agentic_cab/core/ports.py`: `ModelRuntime.close()`, documented as "release session-scoped state, never raises".
- `src/agentic_cab/adapters/model_runtime/anthropic_api.py`: a no-op `close()`.
- `src/agentic_cab/composition.py`: in `run_repl`, bind `model_runtime = runtimes.new()` before the `try`. Call `model_runtime.close()` in the `finally` after the seal and before `runtimes.aclose()`.
- `src/agentic_cab/scenarios/runner.py`: call `model_runtime.close()` in the inner `finally` after the seal, for both owned and injected runtimes. The port already says one instance per conversation.
- `src/agentic_cab/web/app.py`:
  - in `_evict_session`, call `sessions[sid].model_runtime.close()` before `del`;
  - in the lifespan shutdown loop, call `close()` on each live session's runtime.
- Test fakes `_RecordingRuntime` and `_ParkingRuntime` get `close()`.

Failing tests first:
- `tests/unit/test_model_runtime_port.py`: an object without `close` is not a `ModelRuntime`.
- `tests/unit/test_web_model_runtime.py`: `_ParkingRuntime.closed` counts to 1 after lifespan exit, and after a direct `_evict_session`.
- `tests/unit/test_chat_repl.py`: a spy runtime from `ModelRuntimes(new=...)` is closed after `/exit`.
- A scenario-runner test: an injected spy runtime is closed even when a turn raises.

### 4. Document the accepted exception in `docs/ARCHITECTURE.md`

- Add to the invariant 8 row and to the SDK runtime section. The SDK runtime deletes every Claude Code transcript its session created, at all four session ends (`ClaudeAgentSdkRuntime.close`). The accepted exception covers:
  - transcripts left behind when the process is killed before cleanup,
  - any other files Claude Code itself keeps in its config dir.
- The reason, stated in the doc: the SDK offers no supported way to turn persistence off without losing multi-turn resume, and moving `CLAUDE_CONFIG_DIR` breaks subscription login. Claude Code's own `cleanupPeriodDays` setting eventually sweeps leftovers.
- Test: the existing doc and link checks in the gate. The text must avoid the bracket-then-parenthesis link pattern that the link checker misreads.

### 5. README disclosure

- Replace the last sentence of "Which model account it uses" with a plain statement:
  - on `sdk`, Claude Code writes a session transcript (raw chat text) under `~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects/`);
  - the app deletes the transcripts it created when the session ends;
  - a crash can leave some behind;
  - remove them by deleting the matching `.jsonl` files there, or use the `api` runtime, which keeps nothing outside `logs/`.
- Test: the existing README link check passes.

risk: concurrency
- `close()` can run while a web turn is still in flight. The `_closed` flag plus the purge in the turn's `finally` cover this, and the two run on one event loop, with no threads.

## Out of scope

- Moving `CLAUDE_CONFIG_DIR`, `session_store` adapters, or flags passed through `extra_args`. All are rejected above.
- Claude Code files other than session transcripts, such as any prompt history or debug logs. These are covered by the documented exception.
- Cleanup after `SIGKILL` or a crash, and sweeping transcripts left by earlier runs.
- Any change to the `api` runtime beyond a no-op `close()`.

## Self-check

- Criterion 1 is covered by Task 2 (deletion, proven by grepping the config dir after close), Task 3 (all session ends) and Task 4 (the exception for what remains).
- Criterion 2 is covered by Task 2. The only supported mechanism is `delete_session`, and the test asserts deletion happens. `test_options_are_pinned` asserts no store or redirect is set.
- Criterion 3 is covered by Task 5.
