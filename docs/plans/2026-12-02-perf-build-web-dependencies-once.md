# Plan: build web dependencies once per app and close them on shutdown (#36)

## Goal

Stop `web/app.py` from rebuilding expensive dependencies on every request. Today `POST /chat`
opens a new `SqliteStateStore` and re-runs the schema, creates an unclosed `httpx.AsyncClient`,
a new geocoder (so the Nominatim 1 req/s throttle and its lock are per request), a new
`Anthropic()` client and a new `JSONLActionLog`; `POST /sessions` also opens a fresh store and
log, and `GET /sessions/{id}/log` a fresh log. Session state (`_sessions`) and the SSE bus
(`_bus`) are module globals, so two `create_app()` instances in one process share them.

After this change each app builds one store, one HTTP client, one geocoder (sharing that client),
one model client (today's `Anthropic` client; the `ModelRuntime` port of #30 is not required and
not introduced here) and one action log in its lifespan, holds them on `app.state`, and closes
them on shutdown. Sessions and the bus live on `app.state` too. The Nominatim throttle becomes a
true "at most one request per second" spacer driven by `_last_call_at`, shared by every session
of the app because the geocoder is per app.

## Acceptance criteria (verbatim from the issue)

- Store, HTTP client, geocoder, model runtime, and action log are created once in the app lifespan and held on `app.state`; closed on shutdown.
- Module-level `_sessions` and `_bus` move onto the app; two `create_app()` instances share no state (test).
- Nominatim throttle sleeps only when the next call is < 1s after the last (uses `_last_call_at`), shared across sessions (test with an injected clock/sleeper).

## Invariants touched

- **1 (layer direction).** New lifecycle wiring (`WebDependencies`, `build_web_dependencies`)
  lives in `composition.py` (shell level); `web/app.py` imports it as it already imports
  `build_geocoder`. Adapters gain only self-contained methods (`SqliteStateStore.close`, injected
  `monotonic`/`sleep` on `NominatimGeocoder`); nothing below the shell imports `web/` or
  `composition`.
- **2 (structural gate).** Each session still gets its own `WebConfirmationChannel`, built in
  `_create_session` with the app's bus and store. The channel stays the only path to approval;
  sharing the store does not change who resolves a prompt. The startup flush of pending
  confirmations keeps publishing by `session_id`, now into `app.state.bus`.
- **5 (idempotency keys).** `claim_or_recall`/`release_claim` keep running against the same
  `data/state.db` with the same `UNIQUE` constraint; only the number of connections drops from
  one-per-request to one-per-app. Writes stay serialised by the store's existing write lock
  (`check_same_thread=False`), which now actually serialises all web writers because they share
  one connection.
- **6 (action log, per-session file).** "Action log created once" means one `JSONLActionLog`
  per app. That class already routes every row by its own `session_id` to
  `logs/<session_id>.jsonl` and opens the file per `emit` (append-only, no held handle), so a
  single per-app instance acts as the per-session log registry with no change to file layout,
  row kinds or the `requested`/`verified`/`executed`/`outcome` sequence. The per-turn
  `_BusActionLog` wrapper stays (it holds no resources; it only adds the SSE publish for the
  turn's session). Shutdown has no file handle to close for the log; `WebDependencies.aclose`
  documents that and closes the resources that do hold handles.
- **7 (persistence split).** Unchanged: SQLite for drafts/bookings/events/keys, JSONL for the
  action log and the geocode cache.
- **9 (determinism).** The throttle's time source and sleeper are injected (defaults
  `time.monotonic` and `asyncio.sleep` bound at construction, not read at module level); tests
  use a fake clock and a recording sleeper, never real sleeps. `create_app` keeps its injected
  `Clock`.
- **15 (public repo).** Tests use stub model clients and `httpx.MockTransport`; no API key, no
  network. The `Anthropic()` default is constructed without making a request, so building it in
  the lifespan needs no key until a real turn runs.

## Tasks

1. **Nominatim throttle on `_last_call_at` with injected clock and sleeper.**
   Files: `src/agentic_cab/adapters/geocoding/nominatim.py`, `src/agentic_cab/composition.py`
   (`build_geocoder` passes the optional `monotonic`/`sleep` through),
   `tests/unit/test_nominatim_geocoder.py`.
   Change: `NominatimGeocoder.__init__` takes keyword `monotonic: Callable[[], float]` and
   `sleep: Callable[[float], Awaitable[None]]` (defaults `time.monotonic`, `asyncio.sleep`).
   Inside the existing lock: if a previous call happened and `monotonic() - _last_call_at < 1.0`,
   `await sleep(1.0 - elapsed)`; then make the HTTP call and set `_last_call_at = monotonic()`.
   No sleep after the call. Update the module docstring's throttle section.
   Failing tests first (fake clock plus a sleeper that records delays and advances the fake
   clock): first miss never sleeps; a second miss 0.3 s later sleeps exactly 0.7 s; a miss
   1.5 s after the last sleeps not at all; two concurrent misses via `asyncio.gather` are
   serialised and the second sleeps the remainder; cache hits never touch the throttle.
   Replace `test_throttle_sleep_called_after_network_call` and the vacuous
   `test_second_call_within_one_second_waits`, which pin the old sleep-after behaviour.

2. **`SqliteStateStore.close()`.**
   Files: `src/agentic_cab/adapters/state_store.py`, `tests/unit/test_state_store.py`.
   Change: `close()` closes the connection under the write lock when present; a second call is
   a no-op. Lifecycle only, so it is not added to the `StateStore` port.
   Failing test first: after `close()`, a read such as `list_pending_confirmations` raises
   `sqlite3.ProgrammingError`; calling `close()` twice does not raise.

3. **`WebDependencies` and `build_web_dependencies` in the composition root.**
   Files: `src/agentic_cab/composition.py`, `tests/unit/test_composition.py`.
   Change: a frozen dataclass `WebDependencies(store, http, geocoder, model_client, action_log)`
   with `async aclose()` that closes the model client (`close()`), the HTTP client (`aclose()`)
   and the store, each attempted even if an earlier one raises, logging failures to structlog.
   `build_web_dependencies(settings, *, http_factory, model_client_factory)` builds the store
   (`check_same_thread=False`, `apply_schema()` once), the HTTP client from `http_factory`
   (default `httpx.AsyncClient(timeout=10)`), the geocoder via `build_geocoder` over that same
   client, the model client from `model_client_factory`, and one `JSONLActionLog(settings.log_dir)`.
   Failing tests first (`httpx.MockTransport`, `MagicMock` model client): `deps.geocoder` uses
   `deps.http` (a geocode miss goes through the injected transport); `aclose()` leaves
   `deps.http.is_closed` true, the store closed and `model_client.close` called once; a raising
   model-client `close` still closes the HTTP client and store.

4. **Move `_sessions` and `_bus` onto the app.**
   Files: `src/agentic_cab/web/app.py`, `tests/unit/test_isolated_instances.py`,
   `tests/unit/test_web_app_routes.py`, `tests/unit/test_web_origin.py`,
   `tests/unit/test_web_app_runtime_paths.py`.
   Change: delete the module globals. `create_app` sets `app.state.sessions = {}` and
   `app.state.bus = SessionEventBus()` at construction, so they exist before and outside the
   lifespan. `_create_session`, `_authorize`, `_evict_session`, `_evict_stale_sessions` and
   `_expire_dead_session_cookies` take the registry and bus explicitly (keyword `sessions=`,
   `bus=`); routes and the startup flush read them from `app.state`.
   Failing test first, in `test_isolated_instances.py`: two `create_app()` instances (both
   inside their lifespans) have distinct `state.sessions` and `state.bus` objects; a session
   minted in A is absent from B's registry, and B answers 403 to A's session id even when
   presented with A's cookie. Rewrite
   `test_one_apps_cookie_sweep_leaves_the_other_apps_session_cookies_alone` without the
   `_sessions.pop`/restore workaround, and drop the module-docstring caveat about shared globals.
   Replace the `_isolated_sessions` fixtures and the `bus` monkeypatch with reads of
   `fastapi_app.state.sessions` and `fastapi_app.state.bus`; the startup-flush test sets
   `fastapi_app.state.bus` to its recording stub before entering the client.

5. **Build store, HTTP client, geocoder and model client once in the lifespan; close on
   shutdown.**
   Files: `src/agentic_cab/web/app.py`, `tests/unit/test_web_app_routes.py`,
   `tests/unit/test_web_origin.py`.
   Change: `create_app` gains keyword `model_client_factory: Callable[[], Anthropic] | None` and
   `http_client_factory: Callable[[], httpx.AsyncClient] | None` (`None` means `Anthropic` and
   `httpx.AsyncClient(timeout=10)`, resolved at lifespan time). The lifespan calls
   `build_web_dependencies`, sets `app.state.deps`, runs the existing pending-confirmation flush
   with `deps.store`, yields, then awaits `deps.aclose()` in a `finally`. `POST /sessions` and
   `POST /chat` use `deps.store`, `deps.geocoder` and `deps.model_client`; no per-request
   `SqliteStateStore`, `apply_schema`, `httpx.AsyncClient`, geocoder or `Anthropic()` remains.
   Test harness: `_client` enters the `TestClient` context (lifespan) and registers its exit on
   a per-test `ExitStack` fixture; `_async_client` becomes an async context manager that wraps
   `fastapi_app.router.lifespan_context(fastapi_app)` around the `httpx.AsyncClient`, so the
   existing `async with _async_client(app) as client` call sites keep their shape. Tests that
   patch `agentic_cab.web.app.Anthropic` switch to `model_client_factory=lambda: stub`.
   Failing tests first: across one mint and two `POST /chat` turns on two sessions,
   `model_client_factory` is called once and `run_turn` receives the same client every time; a
   spy on `build_handlers` sees the identical `store` and `geocoder` objects for every turn of
   every session; `SqliteStateStore` is constructed exactly once per app lifespan; after the
   client context exits, the HTTP client is closed, the store is closed and the stub model
   client's `close` was called.

6. **One action log per app, still one file per session.**
   Files: `src/agentic_cab/web/app.py`, `tests/unit/test_web_app_routes.py`.
   Change: `deps.action_log` replaces every `JSONLActionLog(log_dir=...)` in the routes (the two
   eviction sweeps, the `/chat` turn under its `_BusActionLog` wrapper, and
   `GET /sessions/{id}/log`).
   Failing tests first: with a stub model client driving one read-only tool turn in each of two
   sessions, a spy on `build_handlers` shows both turns' wrappers delegating to the same
   `deps.action_log`, while rows land only in `logs/<sid_a>.jsonl` and `logs/<sid_b>.jsonl`
   respectively (no cross-session rows), each still following the invariant-6 shape
   (`requested` then `outcome` for read-only tools); an evicted session's `session_cost` row
   lands in its own file via the shared log.

7. **Docs.**
   Files: `docs/ARCHITECTURE.md` (web section: per-app dependency lifetime, `app.state`
   ownership, eviction calls `app.state.bus.close_session`, throttle semantics; update the
   current `_bus.close_session(sid)` mention), `src/agentic_cab/web/app.py` module docstring,
   `src/agentic_cab/composition.py` module docstring.
   Failing test first: none (documentation only); the gate is `make verify` plus a grep that no
   `_sessions`/`_bus` module global or per-request `SqliteStateStore(`/`Anthropic(`/
   `httpx.AsyncClient(` remains in `web/app.py` route bodies.

risk: concurrency

## Out of scope

- The `ModelRuntime` port and any model abstraction (#30); the model client stays today's
  `Anthropic` client, only its lifetime changes.
- Per-session adapters (`UberSimAdapter`, `InMemoryCostMeter`, `GeocodeLedger`) and the
  per-session `WebConfirmationChannel`: they stay per session by design.
- The REPL and scenario runner composition paths (`build_repl_runtime`, `build_scenario_runtime`),
  including their unclosed HTTP clients; candidates for a follow-up in `docs/FOLLOWUPS.md`.
- Making the sync `Anthropic` client async or moving SQLite calls off the event loop.
- Multi-worker deployment, cross-process session sharing, or a process-wide Nominatim throttle
  across separate app instances.
- Any change to gates, git hooks, invariants, schema or the action-log row format.

## Self-check

Criterion 1 (store, HTTP client, geocoder, model runtime and action log built once in the
lifespan, held on `app.state`, closed on shutdown) is covered by task 2 (the store can be
closed), task 3 (one builder and one `aclose` for all five), task 5 (the lifespan owns
`app.state.deps`, routes stop building per request, shutdown closes everything, with tests
counting constructions and checking closure) and task 6 (the action log is the per-app instance,
reconciled with invariant 6's per-session file). Criterion 2 (module `_sessions`/`_bus` move
onto the app; two `create_app()` instances share no state, tested) is task 4. Criterion 3
(throttle sleeps only when the next call is within 1 s of `_last_call_at`, shared across
sessions, tested with an injected clock and sleeper) is task 1 for the timing, and tasks 3 and 5
for the sharing: one geocoder per app means every session's lookups go through one lock and one
`_last_call_at`, which task 5's identity assertion on `build_handlers` confirms. Task 7 keeps the
architecture doc truthful. Seven tasks, within the limit of eight.
