# Plan: one tool catalog and a composition root outside `agent/` (#29)

> **Before you start: the last two criteria conflict.** Criterion 2 says `agent/` must import no adapter. Criterion 4 says existing tests pass "unchanged". Both can't hold literally. Seven test files reach into the old wiring by import path or `patch()` target. Two examples: `agentic_cab.agent.chat.UberSimAdapter` and `agentic_cab.agent.chat.confirm_booking`. Once the adapters and handler closures leave [`agent/chat.py`](../../src/agentic_cab/agent/chat.py), those targets no longer exist. A re-export can't save them. Patching a re-exported name doesn't change what the defining module looks up. And `run_repl` can't be re-exported from `agent/` without an upward edge.
>
> This plan reads "unchanged" as **no assertion changes**: only import lines and `patch()` target strings change. The exact list is in **Test import-path updates** below.
>
> - No gate, hook or invariant text changes.
> - 6 tasks.
> - [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md) gets a Composition node in the layer diagram. Invariant 1 itself is unchanged.

## Goal

Declare each of the seven tools exactly once in `tools/catalog.py`. Move all adapter construction for the REPL, web and scenarios into one composition module, `src/agentic_cab/composition.py`, which sits beside `__main__.py`. After this:

- `agent/` imports only tools, ports and core.
- The scenario runner uses the same handler wiring as production.
- The scenario runner mints a new `turn_id` for every user turn.

The session-close `session_cost` emission keeps working at all three surfaces (`repl_exit`, `scenario_end`, `web_evicted`).

## Acceptance criteria

- [ ] `tools/catalog.py` declares each tool once (name, description, args model, handler factory).
- [ ] One composition module (outside `agent/`) builds dependencies for CLI, web, and scenarios; `agent/` imports no adapter.
- [ ] Scenario runner uses the production wiring and a fresh `turn_id` per turn.
- [ ] No behavior change: transcripts-ci and existing tests pass unchanged.

## Invariants touched

- **1. Layer direction.** This is the point of the change.
  - Today [`agent/chat.py`](../../src/agentic_cab/agent/chat.py) imports 9 adapter modules. After the change it imports none.
  - The new composition module sits at the shell level (beside `__main__.py`, `web/`, `scenarios/`), so its imports of adapters, tools and agent all point down.
  - `tools/catalog.py` imports only `tools/*` and `core/*`.
  - An import-boundary test (Task 3) enforces both rules.
- **2. Structural confirmation gate.** The channel is still injected into the `confirm_booking` and `cancel_booking` handlers and nowhere else:
  - `CLIConfirmationChannel` (reads `/dev/tty`) is built in the composition module.
  - `ScriptedConfirmationChannel` is built for scenarios.
  - `WebConfirmationChannel` stays per session in [`web/app.py`](../../src/agentic_cab/web/app.py).
  - The tool bodies don't change. No `confirmed` parameter appears.
- **6. Action-log rows.** The four-row shape is untouched. The only difference is that scenario rows now carry one `turn_id` per user turn instead of one per run.
- **9. Scenario determinism.** These move into the composition module with identical behaviour:
  - `FrozenClock` started at `scn.clock.start`.
  - The `sim.rng_seed`, `surge_curve` and `availability` settings.
  - Deleting the per-scenario DB before the run.
  - Wiping the per-scenario geocode layer before the run.
  - Committed fixtures used as the only read-only seed.

  ULIDs were already non-deterministic (`session_id`), so fresh `turn_id`s add no new variance.
- **11. ULIDs.** Each turn gets `new_turn_id()`.
- **14. No `print()`.** Console output stays in the REPL rendering code (`agent/chat.py`). The composition module only builds objects.
- **Meter identity (from the cost-ledger phase in [`docs/PHASES.md`](../PHASES.md)).** Each surface still has exactly one `CostMeter`, shared by `run_turn`, both gated handlers and `emit_session_cost`. The existing meter-identity tests cover all three surfaces.

## Tasks

### 1. Tool catalog

- **Files:** new `src/agentic_cab/tools/catalog.py`, [`tools/prepare.py`](../../src/agentic_cab/tools/prepare.py), [`tools/confirm.py`](../../src/agentic_cab/tools/confirm.py), [`tools/cancel.py`](../../src/agentic_cab/tools/cancel.py), [`agent/loop.py`](../../src/agentic_cab/agent/loop.py).
- **Change:**
  - Add `ToolSpec(name, description, args_model, make_handler)` and a `CATALOG` tuple in today's order: geocode, discover, prepare, confirm, cancel, track, list_active.
  - Add `tool_defs()`.
  - Add `build_handlers(*, sim, store, log, clock, channel, geocoder, geocodes, meter, session_id, turn_id_ref)`, with the same keyword signature as today's function in `agent/chat.py`.
  - Move the three inline descriptions (prepare, confirm, cancel) into their tool modules as `DESCRIPTION`. They must stay byte-identical.
  - Each handler factory looks up its tool function as a module global at call time, so tests can patch `agentic_cab.tools.catalog.confirm_booking`.
  - Define `ToolHandler` in the catalog. `agent/loop.py` imports it from there (agent → tools is a downward edge).
- **Failing test first:** `tests/unit/test_tool_catalog.py`. It fails on import before the change. It asserts:
  - seven unique names in the current order;
  - `tool_defs()` equals `pydantic_to_anthropic_tool` applied to each spec;
  - all seven descriptions match today's strings exactly;
  - the keys of `build_handlers(...)` equal the catalog names;
  - a handler reads `turn_id_ref[0]` when it is called, not when it is built. Mutate the ref between two `list_active_bookings` calls and check that the two rows carry different `turn_id`s.

### 2. Composition module

- **Files:** new `src/agentic_cab/composition.py`.
- **Change:** add these functions:
  - `build_geocoder(*, cache_dir, read_only_dirs, http)`. It calls `GeocodeCache` with keyword arguments only, because existing tests check those exact kwargs.
  - `build_repl_runtime(settings, *, channel)`. It builds `SystemClock`, `SqliteStateStore` (with schema applied), `JSONLActionLog`, `UberSimAdapter` seeded from `os.urandom`, `CLIConfirmationChannel` with a new principal, the geocoder, one `InMemoryCostMeter`, one `GeocodeLedger`, `turn_id_ref`, and catalog handlers and tool defs.
  - `build_scenario_runtime(scn, *, data_dir, log_dir, geocode_fixtures_dir, http)`. It does the DB unlink, cache wipe, `FrozenClock`, sim config and `ScriptedConfirmationChannel` that `scenarios/runner.py` does today, then wires the catalog.
  - `new_web_session_adapters(*, store, clock)`. It returns the per-session sim, meter and ledger.
- **Failing test first:** `tests/unit/test_composition.py`. It fails on import before the change. It asserts:
  - the REPL runtime's handlers and tools match the catalog;
  - `state.db` is created under `settings.data_dir`;
  - the geocode cache is writable under the data dir, with the fixtures read-only;
  - the scenario runtime deletes an old DB and an old geocode layer and starts the clock at `scn.clock.start`;
  - each runtime exposes exactly one meter.

### 3. REPL moves out of `agent/`

- **Files:**
  - [`agent/chat.py`](../../src/agentic_cab/agent/chat.py): keeps only `_cli_input_source` and the loop. Rename `_repl_loop` to `repl_loop`. It takes an injected `persist_history: Callable[[list[dict]], None]` instead of importing `write_chat_history`. Delete `_TOOL_DEFS` and the local `build_handlers`.
  - The composition module gains `run_repl(...)` with today's signature. It keeps the `try/finally` → `emit_session_cost(reason="repl_exit")` and constructs `Anthropic()`.
  - [`__main__.py`](../../src/agentic_cab/__main__.py): imports `run_repl` from the composition module.
  - Test import/patch updates for the REPL (listed below).
- **Failing test first:** `tests/unit/test_import_boundaries.py`. It parses every module under `src/agentic_cab/agent/` and `src/agentic_cab/tools/` with `ast`, including function-local and `TYPE_CHECKING` imports, and fails if:
  - `agent/*` imports `agentic_cab.adapters`, `.composition`, `.web` or `.scenarios`;
  - `tools/*` imports `agentic_cab.adapters`, `.agent`, `.composition`, `.web` or `.scenarios`.

  It fails today on 9 imports in `agent/chat.py`. Nothing in `tools/` or `core/` violates these rules today.

### 4. Scenario runner on production wiring, new `turn_id` per turn

- **Files:** [`scenarios/runner.py`](../../src/agentic_cab/scenarios/runner.py), plus test import/patch updates for the runner.
- **Change:**
  - `run_scenario` loads the YAML and creates `httpx.AsyncClient()` itself, so it owns closing it.
  - It calls `build_scenario_runtime(...)`.
  - It sets `turn_id_ref[0] = new_turn_id()` before each user turn.
  - It keeps `Anthropic()`, `run_turn`, the `finally` block (`emit_session_cost(reason="scenario_end")` then `aclose()`), and `write_chat_history`.
  - It keeps `_DEFAULT_GEOCODE_FIXTURES` and `_SCENARIO_GEOCODE_SUBDIR`.
- **Failing tests first:**
  - `tests/unit/test_scenario_runner_turn_ids.py`: a scenario with two user turns, and a stub client that calls `list_active_bookings` once per turn. Assert the two `requested` rows have different `turn_id`s, both valid ULIDs, and that a `session_cost` row with `reason="scenario_end"` is still emitted. It fails today because one `turn_id` is reused.
  - Add a single-declaration check to `test_import_boundaries.py`: `pydantic_to_anthropic_tool(` may be called only in `tools/catalog.py`, and no module outside `tools/` calls a tool function such as `confirm_booking(`. It fails today on `runner.py` and `chat.py`.

### 5. Web on composition and catalog

- **Files:** [`web/app.py`](../../src/agentic_cab/web/app.py), plus test patch updates for the web.
- **Change:**
  - `_create_session` gets sim, meter and ledger from `new_web_session_adapters`. Its signature and the `_SessionState` fields stay the same.
  - `_build_geocoder` becomes a thin wrapper over `composition.build_geocoder`. Tests import it by this name.
  - `POST /chat` uses `catalog.build_handlers` and `catalog.tool_defs()`.
  - Delete the `_TOOL_DEFS` import and `_get_tool_defs`.
  - Eviction and the `/log` route still construct `JSONLActionLog` inside `web/app.py`. That code is web-route plumbing, and keeping it means the eviction `session_cost` test needs no change.
- **Failing test first:** add a check to `test_import_boundaries.py` that no module outside `agent/` imports a `_`-prefixed name from `agentic_cab.agent.*`. It fails today on `web/app.py`'s `_TOOL_DEFS` import.

### 6. Docs

- **Files:** [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md), and the module docstrings of `agent/chat.py`, `web/app.py` and `scenarios/runner.py`.
- **Change:**
  - Add a Composition node to the layer diagram, pointing down to Agent, Tools and Adapters.
  - Change the "Only composition roots …" sentence to name the composition module.
  - Change the session-cost section's REPL path from `agent/chat.py::run_repl` to the composition module.
- **Test:** none. This is docs-only. Tasks 1–5 hold the structural checks, and `make verify` is the gate.

### Test import-path updates

These keep criterion 4 as "no assertion changes". Only import lines and `patch()` target strings change. Re-exports can't help: patching a re-exported name doesn't change what the defining module looks up. Flagged for the reviewer.

| Test file | Lines | Change |
|---|---|---|
| `tests/unit/test_chat_repl.py` | L32 | `_TOOL_DEFS, build_handlers, run_repl` from `agent.chat` → `build_handlers, tool_defs` from `tools.catalog`, and `run_repl` from `composition` |
| | L98 | `_TOOL_DEFS` → `tool_defs()` |
| | L169–191, L254–255, L295, L393, L449, L497–498, L608 | `agentic_cab.agent.chat.{Anthropic, UberSimAdapter, SqliteStateStore, JSONLActionLog, CLIConfirmationChannel, NominatimGeocoder, GeocodeCache}` → `agentic_cab.composition.*` |
| | L256 | `agent.chat._repl_loop` → `agentic_cab.composition.repl_loop` |
| | L588–593, L610–611 | `confirm_booking` / `cancel_booking` → `agentic_cab.tools.catalog` |
| | L609 | `agent.chat.run_turn` unchanged |
| `tests/unit/test_chat_history_redaction.py` | L97, L113 | `run_repl` import and `Anthropic` patch → `composition` |
| `tests/unit/test_gate_route_from_geocoder.py` | L21 | `build_handlers` → from `tools.catalog` |
| `tests/unit/test_scenario_runner_meter_identity.py` | L102–103, L120–121 | `confirm_booking` / `cancel_booking` → `agentic_cab.tools.catalog`; `runner.Anthropic` and `runner.run_turn` unchanged |
| `tests/unit/test_scenario_runner_session_cost_failure.py` | L69 | `runner.JSONLActionLog` → `agentic_cab.composition.JSONLActionLog`; L68 and L70 unchanged (runner still owns `Anthropic` and the httpx client) |
| `tests/unit/test_runner_geocode_cache_path.py` | L81 | `setattr(runner, "GeocodeCache", …)` → setattr on `agentic_cab.composition`; L82–83 and the `_DEFAULT_GEOCODE_FIXTURES` import unchanged |
| `tests/unit/test_web_app_routes.py` | L968, L972–973, L1003–1004, L1108, L1110, L1125 | `agentic_cab.agent.chat.{confirm_booking, cancel_booking, discover_options}` → `agentic_cab.tools.catalog.*` |

`test_web_app_routes.py` needs no other changes: `web.app` keeps `Anthropic`, `run_turn`, `JSONLActionLog`, `_create_session`, `_sessions` and `_SessionState`.

**No change needed:** `test_cost_conservation`, `test_cost_ledger_end_to_end`, `test_web_origin`, `test_isolated_instances`, `test_web_app_runtime_paths`, `tests/scenarios/test_repl_web_parity`, `test_scenario_06_cross_session_dedup`.

**transcripts-ci** runs `render-transcripts --dry-run`, which only validates the YAML schema, so it is unaffected. Committed transcripts are not re-rendered. On the next `make transcripts`, scenario rows will show one `turn_id` per user turn; criterion 3 asks for exactly that. No scenario invariant reads `turn_id`.

risk: gate — the `confirm_booking` and `cancel_booking` handlers get their `ConfirmationChannel` through new wiring on all three surfaces. A mis-wire, such as the scripted channel reaching a live surface, would break invariant 2. Tool bodies don't change. The existing gate, parity and meter-identity tests plus the new composition test cover this.

## Out of scope

- Changing tool bodies, gate logic, fingerprint, re-quote or idempotency behaviour.
- Adding an import-linter dependency (the AST test is enough).
- Moving `web/app.py`'s per-request `SqliteStateStore`, its eviction `JSONLActionLog` or `/log` route construction into the composition module (possible follow-up).
- Narrowing `_SessionState` field types to ports.
- Re-rendering the committed transcripts.
- Changing invariant 1's wording in `CLAUDE.md`.
- Renaming `build_handlers`'s `sim=` keyword.

## Self-check

- Criterion 1 (catalog declares each tool once) → Tasks 1, 4 (single-declaration check)
- Criterion 2 (one composition module; `agent/` imports no adapter) → Tasks 2, 3, 5, 6
- Criterion 3 (runner on production wiring, new `turn_id` per turn) → Tasks 2, 4
- Criterion 4 (no behaviour change; transcripts-ci and existing tests pass) → Tasks 1 (byte-identical descriptions), 3–5 plus the import-path updates (assertions unchanged, only paths). transcripts-ci is unaffected (dry-run schema check). **Flagged:** criterion 4 is met only in the "no assertion changes" sense, because 7 test files need import/patch-path edits.
