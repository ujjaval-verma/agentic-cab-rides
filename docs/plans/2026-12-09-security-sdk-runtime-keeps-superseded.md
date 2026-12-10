# Plan: Issue #131, delete superseded `sdk` runtime forks after every turn

**Scope note.** This needs no gate, hook or invariant change beyond the invariant 8 doc wording the issue asks for, and it fits in 5 tasks. It goes slightly past the issue's Technical Notes in two ways:
- **It sets each fork's id before the turn starts.** The runtime passes `ClaudeAgentOptions.session_id` together with `resume` and `fork_session=True`. This is the only way to delete a failed turn's fork when the turn dies before any message reports its id. The SDK docstring says `session_id` is allowed with `resume` when `fork_session` is set. It is not confirmed that the bundled CLI honours `--session-id` with `--resume --fork-session`. The runtime therefore keeps recording the ids its messages report as a fallback, and Task 2 includes a one-off manual check.
- **The docs need an honest qualifier.** Residue is at most one transcript *between turns*. A kill during a turn can also leave the fork that turn is writing. The doc will say both rather than a flat "one".

## Goal

On the `sdk` runtime, once a turn ends, the only Claude Code transcript left on disk is the one the next turn resumes from. A crash or hard kill between turns then leaves at most one transcript, not every fork the session made. `close()` still deletes everything.

## Acceptance criteria

- [ ] After each successful turn, the SDK runtime deletes every transcript it created except the one the next turn resumes from.
- [ ] Transcripts from failed turns are deleted at the end of the next successful turn, or at session end.
- [ ] A unit test with the fake CLI runs three turns (one failing) and asserts exactly one transcript remains before `close()`, and none after.
- [ ] The invariant 8 exception in `docs/ARCHITECTURE.md` says crash residue is bounded to one transcript.

## Key facts the design rests on

- **The resume pointer** is `ClaudeAgentSdkRuntime._session_id`. It is set only on success, from the `ResultMessage.session_id` that `_Turn.on_result` stores. A failed turn leaves it unchanged, so after a failure the next turn still resumes from the last successful fork. That file must survive a failed turn's purge.
- **Turns run one at a time** under `self._lock`, and each turn's `finally` awaits `messages.aclose()`. The SDK transport's `close()` waits for the CLI child to end, escalating to terminate and then kill. So when a turn succeeds, every earlier turn's child has exited and its file will not change again.
- **`close()` is synchronous and does not take the lock.** It can run while a turn is in flight (web eviction or shutdown). It sets `_closed`, and the in-flight turn purges everything in its `finally`; the existing test `test_a_turn_still_in_flight_at_close_is_deleted_when_it_ends` covers this. Purging is all synchronous code, so it cannot interleave with `close()` on the single event loop.
- **A fork can be on disk before its id is known.** The CLI writes the fork when it receives the prompt, and the fake does the same in `_write_transcript`, before it emits the init frame. If the stream fails in that gap, no message ever reports the id. Today that file is never deleted, even by `close()`. Setting the id up front closes this gap.
- **Deleting ids:** `delete_session(id)` raises `FileNotFoundError` when the file is already gone (ignored) and `ValueError` for an id that is not a UUID.

## Invariants touched

- **8 (PII redaction at the log boundary): strengthened.** Superseded forks, which hold raw address and name text, are deleted after every turn rather than at session end. The accepted exception narrows to "at most one transcript between turns, plus the fork being written if the process is killed mid-turn". A purge failure still logs only a count, never an id or path.
- **9 (determinism): preserved.** The fork id comes from an injected `session_id_factory`. The default is `uuid.uuid4`; there is no module-level `random`. Tests pin it with deterministic `uuid.UUID(int=n)` ids. Session ids never enter the action log, chat history or `model_runtime.turn` event, so scenario output does not change.
- **2 (structural gate): unchanged.** Tool wiring is untouched, and purging never calls a handler.
- **1 (layer direction): unchanged.** All changes stay inside the adapter, its tests and the docs. The `ModelRuntime` port does not change.

## Tasks

### 1. Fake CLI honours a pinned fork id and can fail before its init frame

Files: `tests/_fake_claude_cli.py`.

- If `options.session_id` is set, `FakeClaudeCli` uses it as `self.session_id` instead of the `log.session_counter` value, as the real CLI does with `--session-id`.
- Add a `CliLog` knob, for example `fail_before_init: set[int]` (indexes of CLI instances). For those instances, after `_write_transcript` the fake ends the stream with a protocol error instead of emitting the init `system` frame. This reproduces "fork written, id never reported".
- Failing test first, in `tests/unit/test_claude_agent_sdk_runtime.py`: `test_fake_cli_uses_the_pinned_session_id`. Build `FakeClaudeCli` directly with `ClaudeAgentOptions(session_id=str(uuid.UUID(int=99)))` and assert the transcript path and the init and result frames all carry that id.

### 2. Runtime assigns and records each fork's id before the turn starts

Files: `src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`.

- Add a `session_id_factory: Callable[[], str] = lambda: str(uuid.uuid4())` keyword argument to `ClaudeAgentSdkRuntime.__init__`, stored on the instance.
- In `run_turn`, still under the lock and before `query()`, generate `fork_id`, add it to `self._created` immediately, and pass it through `options(...)` as `session_id=fork_id`, with `resume` and `fork_session=True` as now.
- Keep `turn.note_session` merging message-reported ids. That is the fallback if a CLI ignores the flag.
- Update the module docstring's Session bullet.
- Failing tests first:
  - **Extend `test_options_are_pinned`:** `opts.session_id` equals the factory's first id, and on turn 2 `opts.resume` equals turn 1's id and `opts.session_id` is a new id.
  - **`test_close_deletes_a_fork_written_before_its_id_was_reported`:** turn 1 succeeds; turn 2 uses `fail_before_init` and raises. Before `close()`, turn 2's file exists. After `close()`, no transcripts remain. This test fails today because that id is never learned.
- **Manual check, recorded in the PR, not a gate:** one real `sdk` REPL session of two turns. The second turn's init `session_id` must equal the pre-assigned id, and that id's `.jsonl` must exist under the config dir. If the CLI ignores the flag, the fallback still works; the PR says so and the follow-up goes to `docs/FOLLOWUPS.md`.

### 3. Purge everything except the resume id after every turn

Files: `src/agentic_cab/adapters/model_runtime/claude_agent_sdk.py`.

- Change `_purge` to `_purge(self, keep: str | None) -> None`:
  - It deletes every id in `self._created` except `keep`.
  - It then sets `self._created` to `{keep}` when `keep` is in it, otherwise to the empty set.
  - It still ignores `FileNotFoundError`, counts `OSError` and `ValueError`, and logs only the count under `model_runtime.sdk.transcript_delete_failed`.
- **Success path.** Right after `self._session_id = turn.session_id`, call `self._purge(keep=None if self._closed else self._session_id)`. This deletes the previous resume fork and any failed-turn forks.
- **Failure path.** In the `finally`, after merging the turn's ids:
  - If `_closed`, call `_purge(keep=None)`, as today.
  - Otherwise, delete this turn's own ids (excluding `self._session_id`) right away, but leave them in `_created`. The next successful purge or `close()` then deletes again any file a dying child wrote late.
- `close()` becomes `self._closed = True; self._purge(keep=None)`.
- Failing test first, the acceptance test: **`test_only_the_resume_fork_survives_between_turns`.**
  - Setup: `CliLog(config_dir=...)` and a brain whose turn 2 calls `geocode_address`, with a `_boom` handler that raises.
  - Turn 1 ("Pick me up at 221B Baker Street, I am Ada Lovelace") succeeds.
  - Turn 2 fails.
  - Turn 3 succeeds.
  - Before `close()`: assert `_transcripts(config_dir)` is exactly one file, named after turn 3's id. Assert `log.options[2].resume == turn 1's id`, which proves the failed turn did not move the pointer.
  - After `rt.close()`: assert no transcripts remain and no "Baker" or "Lovelace" text is left.
  - Also assert that exactly one transcript (turn 1's) remains straight after turn 2 fails.

### 4. Concurrency: `close()` during an in-flight turn, then a successful finish

Files: `tests/unit/test_claude_agent_sdk_runtime.py`, plus the adapter only if the test fails.

- Failing test first, **`test_close_mid_turn_after_prior_turns_leaves_nothing`:**
  - Turn 1 succeeds.
  - Turn 2 parks in a `_slow` handler.
  - Call `rt.close()`, release the handler, and await turn 2. It succeeds.
  - Assert no transcripts remain, including turn 2's own fork. The success-path purge must not keep a resume id once `_closed` is set.
- Keep `test_a_turn_still_in_flight_at_close_is_deleted_when_it_ends` and `test_close_is_idempotent_and_never_raises` green. Update `test_close_deletes_every_transcript_the_session_created`, whose "2 transcripts before close" assertion becomes 1.

### 5. Docs: residue bounded to one transcript between turns

Files: `docs/ARCHITECTURE.md`, `README.md`.

- **Invariant 8 row in `docs/ARCHITECTURE.md`:** after each turn the runtime deletes every transcript it created except the one the next turn resumes from (failed turns' forks included, their ids assigned before the turn starts). `close()` deletes that last one. The **Accepted exception** becomes:
  - at most one transcript when the process is killed between turns;
  - the fork being written, too, when it is killed mid-turn;
  - any other files Claude Code keeps in its config dir.

  The reasons stay as they are.
- **SDK runtime section in `docs/ARCHITECTURE.md`** (the paragraph that says "`close()` deletes exactly those at session end"): the same change in one sentence.
- **`README.md`, "What `sdk` keeps outside this repo":** "a crash or a killed process can leave some behind" becomes "can leave the latest transcript (two if killed mid-turn) behind".
- Test: the existing doc and link checks in the gate. Avoid the bracket-then-parenthesis pattern that the link checker misreads.

risk: concurrency
- `close()` can run while a turn is in flight. With `_closed` set, the success-path purge must use `keep=None` (Task 4 covers this).
- The failed turn's own fork is deleted right after `aclose()` returns. If a child wrote late, the id stays in `_created`, so the next purge retries it.

## Out of scope

- Moving `CLAUDE_CONFIG_DIR`, using a `session_store`, or passing `extra_args` flags. All were rejected in the #103 plan.
- Sweeping transcripts left by earlier crashed runs, or files that no id this runtime created or learned points to.
- Limiting `delete_session`'s search to one project with its `directory=` argument.
- Any change to the `api` runtime, the `ModelRuntime` port, or the session-end wiring in `composition.py`, `scenarios/runner.py` and `web/app.py`.

## Self-check

- **Criterion 1** (keep only the resume fork after a success): Task 3's success-path `_purge(keep=...)`, asserted by `test_only_the_resume_fork_survives_between_turns`.
- **Criterion 2** (failed forks deleted by the next success or session end): Task 3 retains failed ids for the next success or `close()`, and Tasks 1 and 2 make sure a fork whose id was never reported is still known and deleted.
- **Criterion 3** (three-turn test with one failure, one file before `close()`, none after): Task 3's acceptance test exactly.
- **Criterion 4** (the docs say residue is bounded to one): Task 5, with the mid-turn qualifier stated openly.
- Concurrency with `close()` is covered by Task 4. All five tasks start with a failing test or, for Task 5, an existing doc check.
