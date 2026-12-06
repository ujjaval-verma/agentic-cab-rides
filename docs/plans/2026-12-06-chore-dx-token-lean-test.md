# Plan: issue #34, chore(dx): token-lean test and tooling output

## Current state (measured on `main` at 4333df2)

- The eviction test `test_exceeding_max_sessions_evicts_lru_first` takes 0.06–0.08s. Run with `-s`, it prints 66 `web.session.created` info lines, one `web.session.evicted`, and `web.chat.task.done exc=None`. There are no tracebacks, so the ~20s in the issue is out of date.
- The Nominatim throttle tests in `tests/unit/test_nominatim_geocoder.py` already inject a fake clock and sleeper (`_FakeClock`). Three other tests still monkeypatch `nominatim.asyncio.sleep`, because `build_web_geocoder` and `build_web_dependencies` don't pass `sleep`/`monotonic` through.
- `addopts` already has `-q` and `-ra`. It has no `--tb` setting, and the full third-party `StarletteDeprecationWarning` block prints on every run.
- `make test-fast`: 988 passed, 2 skipped, 1 deselected. Wall time 9.61s via make (pytest reported 5.34s in a separate run).

## Goal

Make the default pytest output and `make test-fast` output short: one line per failure, and one summary line on success. Add tests that fail if the eviction test gets slow or starts printing tracebacks, or if a Nominatim throttle test starts sleeping for real. Record `make test-fast` wall time before and after.

## Acceptance criteria (verbatim)

- pytest defaults to `-q --tb=short` with warnings summarized; `make test-fast` prints one line per failure plus a summary on success.
- The eviction test runs in < 2s and emits no tracebacks.
- Nominatim throttle tests use an injected sleeper (no real 1s sleeps).
- `make test-fast` wall time recorded before/after in the PR.

## Invariants touched

- **9 (Determinism):** throttle timing in tests uses an injected `monotonic`/`sleep`. Production defaults (`time.monotonic`, `asyncio.sleep`) do not change.
- **12 (No `--no-verify`):** `make verify` still runs `test-fast`. Hooks are not edited; only the flags passed to pytest change.
- **13 and 14 (no TODO markers, no `print()`):** the output plugin writes through pytest's terminal reporter and lives under `tests/`.
- **1 (layer direction):** the new `sleep`/`monotonic` keyword arguments are added only in the composition root (`composition.py`).

## Tasks

1. **pytest defaults: `-q --tb=short`, warnings summarized.** Files: `pyproject.toml`, new `tests/unit/test_pytest_config.py`.
   - Failing test first: `test_pytest_addopts_are_token_lean` loads `pyproject.toml` with `tomllib` and asserts `addopts` contains `-q`, `--tb=short` and `--disable-warnings`.
   - Then add the flags.
   - Add a `filterwarnings` entry that ignores only the third-party `StarletteDeprecationWarning` from `fastapi/testclient.py`, with a one-line rationale.
   - Keep `--strict-markers` and `--strict-config`.
2. **Lean-output pytest plugin.** Files: new `tests/_plugins/lean_output.py`, `tests/conftest.py` (register it and add a `--lean` option), new `tests/unit/test_lean_output.py`.
   - Failing tests first, run with `pytester`:
     - a suite of only passing tests prints exactly one non-empty line, the summary;
     - 2 failing tests and 1 passing test print exactly 2 `FAILED path::name - msg` lines plus the summary, with no traceback text.
   - With `--lean`, the plugin:
     - drops the progress letters and the percentage column;
     - forces `--tb=no` and `-rfE`;
     - drops the header and the snapshot report.
   - Without `--lean`, output does not change.
3. **Wire `make test-fast` to lean output.** Files: `Makefile`, `tests/unit/test_pytest_config.py`.
   - Failing test first: `test_make_test_fast_uses_lean_output` asserts the `test-fast` recipe passes `--lean` and keeps `-m "not scenario and not slow"`.
   - The `verify` dependency chain does not change.
4. **Eviction test guard: fast, no tracebacks.** File: `tests/unit/test_web_app_routes.py`.
   - Extend `test_exceeding_max_sessions_evicts_lru_first` to:
     - use `structlog.testing.capture_logs()` and assert that no event has `exc_info`, an `exception` key, or level `error`/`critical`;
     - assert every `web.chat.task.done` event has `exc=None`;
     - assert `"Traceback"` does not appear in captured stdout or stderr;
     - assert elapsed time is under 2.0s.
   - Confirm the guard goes red by temporarily making the stubbed model client raise, then revert.
   - If an assertion trips, fix the test fixtures, not production code.
5. **Expose throttle injection through the web composition root.** Files: `src/agentic_cab/composition.py`, `tests/unit/test_web_app_runtime_paths.py`.
   - Failing test first: `test_build_web_geocoder_uses_injected_sleeper`. With a fake clock, two cache misses 0.3s apart give `clock.sleeps == [approx(0.7)]`.
   - Add keyword-only `monotonic=None, sleep=None` to `build_web_geocoder` and `build_web_dependencies`, and route them through `build_geocoder`.
6. **Replace `asyncio.sleep` monkeypatches with injected sleepers.** Files: `tests/unit/test_composition.py`, `tests/unit/test_isolated_instances.py`, `tests/unit/test_web_app_runtime_paths.py`, `tests/unit/test_nominatim_geocoder.py`.
   - Failing test first: `test_no_test_patches_nominatim_asyncio_sleep` greps `tests/` for `nominatim.asyncio.sleep` and expects no hits. It finds 3 today.
   - Move `_FakeClock` into a shared test helper and inject it at those call sites.
   - Make `_make_geocoder` always inject the fake clock.
7. **Record wall time before and after.** Nothing changes in the tree; the numbers go in the PR body.
   - Report the median of 3 `make test-fast` runs on the base commit and on the branch.
   - Show sample lean output for a success and for one injected failure.
   - `make verify` and `make transcripts-ci` must be green.

risk: none

## Out of scope

- Production throttle behaviour and the Nominatim 1 req/s policy.
- Session eviction logic.
- Moving `fastapi.testclient` to `httpx2` (the warning is filtered, not fixed).
- Hook definitions.
- Global structlog configuration.
- Scenario and slow suites.

Self-check: Tasks 1–3 cover criterion 1, Task 4 criterion 2, Tasks 5–6 criterion 3, and Task 7 criterion 4.
