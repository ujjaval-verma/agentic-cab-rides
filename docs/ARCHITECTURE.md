# Architecture

Agentic Cab Rides is a layered Python service: a thin CLI/web shell drives an
agent that reaches the model through the `ModelRuntime` port (Claude Agent SDK
by default, the Anthropic API on request), which calls deterministic tool functions, which
talk to swappable adapters through narrow ports. Every layer depends only on
the layer below it; nothing reaches across. This document maps that structure,
the ports that separate the layers, and where each invariant in `CLAUDE.md`
is enforced.

This file owns the durable architecture story. Invariants live in
[`CLAUDE.md`](../CLAUDE.md); the phase contract lives in
[`docs/PHASES.md`](PHASES.md); the production-readiness writeup is
[`docs/WRITEUP.md`](WRITEUP.md). Type and port definitions are authoritative
in code (`src/agentic_cab/core/types.py`, `src/agentic_cab/core/ports.py`).

## Layer diagram

```mermaid
graph TD
    CLI["CLI shell<br/><code>src/agentic_cab/__main__.py</code>"]
    Web["Web shell<br/><code>src/agentic_cab/web/</code>"]
    Composition["Composition root<br/><code>src/agentic_cab/composition.py</code>"]
    Agent["Agent loop<br/><code>src/agentic_cab/agent/</code>"]
    Tools["Tools + catalog<br/><code>src/agentic_cab/tools/*</code>"]
    Ports["Ports (Protocols)<br/><code>src/agentic_cab/core/ports.py</code>"]
    Adapters["Adapters<br/><code>src/agentic_cab/adapters/*</code>"]

    CLI --> Composition
    Web --> Composition
    CLI --> Agent
    Web --> Agent
    Composition --> Agent
    Composition --> Tools
    Composition --> Adapters
    Agent --> Tools
    Tools --> Ports
    Ports --> Adapters
```

Arrows point only down. The agent never imports an adapter directly; it only
calls tools, and tools take ports (not concrete classes) as parameters. Each of
the seven tools is declared once in `tools/catalog.py` (name, description, args
model, handler factory); every surface builds its tool definitions and handlers
from it. `composition.py` is the one place that constructs adapters for the
REPL, the web sessions and the scenario runner, and hands each surface's
`ConfirmationChannel` to the catalog's gated handlers.
The agent drives the model only through the `ModelRuntime` port
(`agent/loop.py::run_turn` delegates to it), so `agent/` imports neither
`anthropic` nor `claude_agent_sdk`; the two runtimes live in
`adapters/model_runtime/` and only `composition.py` builds them.
`tests/unit/test_import_boundaries.py` enforces the `agent/`, `tools/` and
`adapters/` edges.

## Runtime topology

The layer diagram above describes code dependencies. This section describes
how the same layers are assembled into running processes today. The project
ships two first-class surfaces (REPL and web) and one batch surface
(scenarios); production deployment is out of scope and discussed in
[`docs/WRITEUP.md`](WRITEUP.md).

| Surface | Entry point | Process model | Confirmation channel | Per-session state |
|---------|-------------|---------------|----------------------|-------------------|
| **REPL** | `make repl` → `python -m agentic_cab repl` | One long-lived Python process. Stdin loop reads chat input; agent calls tools in-process. | `CLIConfirmationChannel` reads bare y/n from `/dev/tty` — a separate file handle from stdin, so chat text cannot inject approvals. | Adapter instance lives for the whole process; provider in-memory caches (`_option_cache`, `_intent_cache`) survive across turns naturally. |
| **Web** | `make web` → `uvicorn agentic_cab.web.app:create_app --factory` | Single uvicorn worker, FastAPI app. One browser tab = one server-minted `session_id` (`POST /sessions`). SSE stream pushes assistant tokens and gate prompts, fanned out per-subscriber so every open tab gets every event, with pending prompts replayed to a new stream; `POST /sessions/{session_id}/confirmations/{subject_id}` delivers the y/n. Requests with a non-loopback `Host` get 400 (`TrustedHostMiddleware`); state-changing requests with a foreign `Origin` get 403 (`SameOriginMiddleware`). Errors reach the browser as `"internal error"` plus a `correlation_id`. See "Web session authentication" below. | `WebConfirmationChannel` blocks the tool call on an `asyncio.Future` resolved by the POST handler — only the caller's own session channel is reachable. | `UberSimAdapter` is memoized per `session_id` (PR #8) so option/intent caches survive within a session. They do not survive worker restart — see WRITEUP §2 "Provider option durability". |
| **Scenarios** | every scenario's offline replay in `make test-fast` (so `make verify` and CI) and `make test`; `make test-scenarios` adds the `scenario`-marked tests, `make transcripts` (live model), `make record SCENARIO=<name>` (re-record) | Per-scenario in-process run with a `FrozenClock` and a `ScriptedConfirmationChannel`. Each scenario is a fresh state DB and adapter under a `tmp_path`. Tests drive the model through `ReplayRuntime`, which plays `fixtures/model/<scenario>/` with no model, key or quota and fails loudly on a missing or stale recording (see [`docs/MODEL_REPLAY.md`](MODEL_REPLAY.md)). | `ScriptedConfirmationChannel` reads decisions from the scenario YAML; under replay too, since a recording holds only the model's tool inputs, never a decision. | Isolated per run; not shared with REPL/web. |

Shared by all three surfaces:

- **State** — SQLite (`<data dir>/state.db` for interactive surfaces — `data/` unless `AGENTIC_CAB_DATA_DIR` is set — and a per-scenario DB). WAL journaling; same schema (`adapters/schema.sql`) regardless of surface.
- **Action log + chat history** — per-session JSONL: the action log under `<log dir>` (`<session_id>.jsonl`, from `AGENTIC_CAB_LOG_DIR`, default `logs/`) and chat history under `<chat dir>` (`<session_id>.chat.jsonl`, from `AGENTIC_CAB_CHAT_DIR`, default: the log dir). REPL and web of one instance write to the same dirs. `session_id` is validated as a canonical ULID at every input boundary (web request models, `scripts/replay.py`, `make replay`), and path builders in `core/paths.py` resolve the final path and refuse anything outside its dir.
- **Geocode cache** — read-only committed fixtures + writable cache under the data dir. Both layers hold one JSON per `sha1(query.strip().lower())`. Lookups try the writable cache (`<data dir>/geocode/`, or `AGENTIC_CAB_GEOCODE_CACHE_DIR`; gitignored, because entries keep the raw query) and then the committed `fixtures/geocode/`, which nothing writes at runtime. Scenario runs read the same fixtures but never the live cache: each scenario gets its own writable layer (`<data dir>/scenario-geocode/<name>/`), wiped at the start of every run, so the committed fixtures are the only seed and transcripts stay reproducible.
- **Runtime settings** — `core/settings.py::RuntimeSettings.from_env` resolves the data, log, chat and geocode-cache dirs and the web port from `AGENTIC_CAB_*` (see `.env.example`). Only composition roots (`__main__.py`, `create_app`, `composition.py::run_repl`, `scripts/replay.py`) call it; `composition.py` builds every surface's adapters from the resolved settings. Instances with disjoint values run side by side; the action log stays under the log dir and chat history under the chat dir (default: the log dir).
- **Model runtime** — `AGENTIC_CAB_MODEL_RUNTIME` picks it (`composition.py::build_model_runtimes`). `sdk` (default): `ClaudeAgentSdkRuntime` runs each turn through the Claude Agent SDK on the user's Claude Code login, with the catalog served as an in-process MCP server (`mcp__cab__*`), every built-in Claude Code tool off (`tools=[]`), no user/project settings (`setting_sources=[]`), and the conversation carried by `resume` + `fork_session` of the last committed SDK session. One instance per REPL process, per web session and per scenario run; construction does no I/O. Claude Code writes every forked session as a transcript under its config dir; the runtime assigns each fork's id before its turn starts (and records each id its messages report), deletes every transcript it created except the next turn's resume point after each turn, and `close()` deletes that last one at session end (REPL exit, scenario end, web eviction and shutdown; a turn still in flight deletes its own when it ends). What can remain is the accepted exception on the invariant 8 row below. `api`: `AnthropicApiRuntime` calls `AsyncAnthropic.messages.create` with `ANTHROPIC_API_KEY`; one client per app or REPL, closed at shutdown. Neither call blocks the event loop. If `ANTHROPIC_API_KEY` is set in `sdk` mode, composition logs `model_runtime.sdk.api_key_present` (the name only), because Claude Code would bill the key instead of the login. Scenarios in the test suite use neither: `composition.py::build_replay_runtime` builds a `ReplayRuntime` that replays the scenario's recorded turns through the real catalog handlers, and `make record` wraps the default runtime in a `RecordingRuntime` to re-record them. Replay is not an `AGENTIC_CAB_MODEL_RUNTIME` value. Format, mismatch errors and when to re-record: [`docs/MODEL_REPLAY.md`](MODEL_REPLAY.md).
- **Secrets** — `.env` symlinked from `~/.config/agentic-cab-rides/.env`; loaded at process start. `ANTHROPIC_API_KEY` is needed only for `AGENTIC_CAB_MODEL_RUNTIME=api`.

### Web session authentication

`POST /sessions` mints three server-side values: the `session_id` (ULID,
returned in the body), a **token** (`secrets.token_urlsafe(32)`, 256 bits),
and a **principal** (`principal_id`, a ULID). The token is set only as an
`HttpOnly; SameSite=Strict; Path=/` cookie named
`cab_session_<port>_<session_id>` — one per session so tabs never clobber each
other — with `Max-Age` of 8 hours. The `<port>` is `AGENTIC_CAB_WEB_PORT`
(the port served): browsers do not separate cookies by port, so two instances
on one host see each other's cookies, and the port keeps each instance to its
own. The cookie is set once and does not slide,
so it is deliberately longer than the 1-hour idle TTL (which does slide) rather
than equal to it. Each `POST /sessions` also expires any `cab_session_<port>_*`
cookie (this instance's only) the request carries whose session is no longer
held server-side, so page reloads cannot pile up dead cookies until the
`Cookie` header overflows.
The token is never returned in a body, logged, or put in a URL (a cookie
rather than a header because `EventSource` cannot set headers, and a query
string would leak into access logs). `SameSite=Strict` blocks cross-site POSTs
to the confirmation route. `Secure` is not set because `make web` serves plain
http on localhost.

`SameSite=Strict` is not enough on its own: `localhost:3000` and
`localhost:8000` are the *same site*, so a page served from another port still
gets the cookie attached, and a DNS-rebinding page reaches the server under a
hostname it controls. Two middlewares in front of every route close both gaps:

- **Host allowlist.** `TrustedHostMiddleware` (`www_redirect=False`) accepts
  only `Host` values `127.0.0.1`, `localhost`, and the configured bind host;
  anything else gets 400. The bind host is the `bind_host` argument to
  `create_app` (`python -m agentic_cab web --host X` passes it), else the
  `AGENTIC_CAB_WEB_HOST` environment variable, which `make web` / `make demo`
  set from `WEB_HOST` because `uvicorn --factory` cannot pass arguments.
  All-interfaces bind addresses add nothing, and `"*"` raises `ValueError`, so
  configuration can never switch the check off.
- **Same-origin check.** `SameOriginMiddleware` (`web/origin.py`, plain ASGI so
  the `/events` SSE stream is untouched) refuses with 403 any `POST`, `PUT`,
  `PATCH` or `DELETE` whose `Origin` header is present and is not the server's
  own origin, defined as `f"{scheme}://{Host}"` compared case-insensitively.
  `Origin: null`, another port and another scheme are all refused; a request
  with no `Origin` passes (non-browser clients send none; browsers always send
  it on POST). A refusal is logged as `web.origin.rejected` with method and
  path only. It covers `POST /sessions`, `POST /chat` and the confirmation
  route, and any state-changing route added later.

Order: the Host check is outermost and runs first, so a request with both a
foreign `Host` and a foreign `Origin` gets 400. The Origin check depends on
that order — once `Host` is confined to the allowlist, an `Origin` equal to it
is on an allowed host with the port and scheme the browser actually used. A
refused confirmation POST never reaches `WebConfirmationChannel.resolve`.

Every session route requires the cookie, checked with `hmac.compare_digest`:
`POST /chat`, `GET /events`, `POST /sessions/{id}/confirmations/{subject_id}`,
and `GET /sessions/{id}/log`. Unknown, evicted, cookie-less, or mismatched
sessions all get the same 403; an authorized caller naming a `subject_id` not
pending in its own session gets 404. Sessions are created only by
`POST /sessions` — an evicted id is never revived.

Token vs principal: the token is a credential (proves "this browser owns this
session") and lives only in process memory and the cookie. The principal is
an identifier (who approved) and is recorded as `approver_id` on the
`verified` row. The confirmation body carries only `approved`; the approver is
set inside `WebConfirmationChannel`, whose `resolve()` has no approver
parameter at all.

SSE delivery (`web/sse.py`, `SessionEventBus`) is per-subscriber: each
authorized `GET /events` stream opens its own queue, and `publish` fans every
row out to all of the session's subscribers, so two tabs (or a reconnect that
overlaps a dying connection) each receive every event, `pending_confirmation`
included. Each queue holds at most 256 rows; a subscriber that falls that far
behind is disconnected (queue drained, stream ended) rather than silently
losing a row, and its `EventSource` reconnects on its own. A new stream first
replays the prompts still pending on its own session's channel
(`WebConfirmationChannel.pending_events()`), so a prompt published during a
reconnect gap still reaches the human. Seeing a prompt grants nothing: one
`resolve()` decides, once, with the session's principal. A bus entry exists
only while it has a subscriber: `publish` with no subscriber drops the row and
creates nothing, the stream's subscription is closed when the client
disconnects, and session eviction (idle or LRU) calls
`app.state.bus.close_session(sid)` to end that session's streams. Publishes to
unknown or evicted ids therefore cannot grow memory; the JSONL action log stays
the durable record.

Dependency lifetime: each `create_app()` owns its state on `app.state`, so two
apps in one process share nothing. The session registry (`app.state.sessions`)
and SSE bus (`app.state.bus`) are set when the app is built. The app lifespan
calls `composition.build_web_dependencies` once and keeps the result on
`app.state.deps`: one `SqliteStateStore` (schema applied once, one connection
whose write lock serialises every web writer), one `httpx.AsyncClient`, one
`NominatimGeocoder` over that client, one `ModelRuntimes` source (tests
inject `model_runtimes_factory` / `http_client_factory`; each session takes
its own runtime from it in `_create_session`), and one
`JSONLActionLog`. That single log still writes one file per session: it routes
each row by its own `session_id` to `logs/<session_id>.jsonl` and opens the
file per `emit`. On shutdown, `WebDependencies.aclose()` closes the model
runtimes (the `api` client; a no-op for `sdk`), the HTTP client and the store, each tried even if an earlier close
fails. The log holds no file handle, so it has nothing to close. Per-session
pieces (sim, cost meter, geocode ledger, `WebConfirmationChannel`) are still
built per session in `_create_session`.

Nominatim throttle (at most 1 request/second, per its usage policy): the
geocoder keeps one lock and `_last_call_at` (monotonic). A cache miss waits
only for the rest of the second since the previous request. The first request,
and any request a second or more after the last, goes straight out, with no
sleep afterwards. The geocoder is per app, so every session of an app shares
one spacing. Separate processes each have their own.

Error contract: the browser never sees exception text. A failed chat turn
publishes `{"kind": "error", "message": "internal error", "correlation_id": …}`
on the SSE stream, and any unhandled route exception returns 500
`{"detail": "internal error", "correlation_id": …}`. The `correlation_id` is a
ULID (`core/ids.py::new_correlation_id`, injected into `create_app` as
`correlation_ids`); the exception and traceback are logged to structlog only
(`web.chat.error` / `web.unhandled_error`) under the same id. The confirmation
404 detail is the constant `"no pending confirmation"` and never echoes the
requested `subject_id`.

Not deployed today: no container, no orchestrator, no horizontal scale. The web surface assumes a single worker (in-memory adapter memoization is per-process; SSE expects sticky sessions). Production direction — a worker pool with shared-store option durability, secrets-manager-backed credentials, and a polling `track_booking` loop — is sketched in [`docs/WRITEUP.md`](WRITEUP.md) §2 and the priority list in §3.

## Ports

| Port | File | Responsibility | Implementations today |
|------|------|----------------|----------------------|
| `BookingProvider` | `core/ports.py` | Marketplace adapter: `discover` / `prepare` / `confirm` / `track` / `cancel`, plus `quote_cancel_fee(booking) -> CancelQuote \| NotCancellable` (a not-cancellable status is a typed outcome, never a raise). `confirm` takes the `Draft`; `track`, `cancel` and `quote_cancel_fee` take the `Booking`. Providers persist nothing: the tools load and save drafts and bookings. Idempotency key required on every mutation. | `UberSimAdapter`, `MockAppointmentProvider` |
| `ConfirmationChannel` | `core/ports.py` | Owns the y/n decision for every state-mutating action. The agent cannot self-approve. Every channel attests what it showed as `ConfirmationResult.evidence` (`ConfirmationDetails`: presented-payload hash, option fingerprint, displayed price, `presented_at`, `decided_at`, channel, approver id), built with `confirmation_evidence(...)` from its own clock. | `CLIConfirmationChannel` (TTY), `WebConfirmationChannel` (SSE + POST), `ScriptedConfirmationChannel` (scenarios) |
| `PolicyPort` | `core/ports.py` | Decides whether an action may be put to the human: `allow`, `deny` or `escalate`, with reason codes. It can stop a prompt but never approve. `ref` identifies the policy in force. See "Policy" below. | `YamlPolicy` |
| `ActionLog` | `core/ports.py` | Append-only JSONL emission, four rows per gated action, plus at most one session-level `session_cost` row and one `session_seal` row per session close (outside the per-action contract). PII redacted at the boundary; the adapter then hash-chains every row (`prev_hash`/`row_hash`, see "Tamper evidence"). | `JSONLActionLog` |
| `StateStore` | `core/ports.py` | SQLite-backed durable state: drafts, bookings, booking_events, idempotency_keys, pending_confirmations. `update_booking_status(..., expected_status=)` is a compare-and-set that writes the status and one `booking_events` row in a single transaction and returns whether it applied. | `SqliteStateStore` |
| `Clock` | `core/ports.py` | Now-source plus a monotonic counter (`monotonic_ns`) for call-latency timing. Real time in interactive mode, frozen/deterministic in scenario mode. | `SystemClock`, `FrozenClock` |
| `GeocoderPort` | `core/ports.py` | Address → `{formatted, lat, lng, confidence}`. Cached. | `InMemoryGeocoder`, `MapboxGeocoderAdapter` |
| `ModelRuntime` | `core/ports.py` | Runs one agent turn: `run_turn(user_message, history, tools, handlers, meter, clock) -> (final_text, new_history)`. Calls the model, runs the tools it asks for through `handlers`, and records one `LLMCall` per model call on the meter. Pins `MODEL_ID`, sends no `temperature`. `history` is the caller's record of the conversation; a runtime may keep the conversation itself (the SDK runtime resumes its own session and only appends to `history`), so one instance serves one conversation and gets back the history it returned. `close()` ends the session (synchronous, idempotent, never raises): the SDK runtime deletes its Claude Code transcripts, the API runtime has nothing to release. Tool-exception contract below. | `ClaudeAgentSdkRuntime` (default, Claude Code login), `AnthropicApiRuntime` (API key), `ReplayRuntime` (scenario tests), `RecordingRuntime` (wraps another, for `make record`) |

**`ModelRuntime` tool-exception contract.** When a catalog handler raises, both
runtimes: (a) raise that same exception object from `run_turn`; (b) run no other
handler in that turn; (c) do not call the model again in that turn, so no
`tool_result` for the failed call reaches it; (d) return no history, so the caller
keeps its previous one (the REPL prints the error and continues, the web publishes
its `error` event, the scenario runner aborts through its `finally`); (e) leave the
model calls made before the failure recorded on the meter. The SDK runtime gets
there by parking the failed MCP tool call and cancelling the query, which tears
down the in-process MCP server and the Claude Code child; a tool result the SDK
itself marks as an error (for example, arguments that fail the input schema) ends
the turn the same way, as `ToolCallRejected`.

## Invariants and where they live

Each row maps a `CLAUDE.md` invariant to the layer that enforces it.
This is the audit map: if you want to verify the project still honours
an invariant, read the file in the "Enforced in" column.

| # | Invariant (abbrev.) | Enforced in |
|---|---------------------|-------------|
| 1 | Strict layer dependency direction | This document + code review, plus `tests/unit/test_import_boundaries.py` (AST check: `agent/` imports no adapter or shell module, `tools/` imports no adapter, agent or shell module; no adapter imports or names a `StateStore`; only `tools/catalog.py` declares tools; only `composition.py` constructs session adapters). Session-close cost emission (`agent/session_cost.py`) is an agent-level use of the `CostMeter`/`ActionLog` ports, like `agent/loop.py`'s existing `CostMeter` recording: it imports ports only, never an adapter, so it is not layer drift |
| 2 | Structural confirmation gate | `tools/gated.py::run_gated` (the only `channel.request` call; `tools/confirm.py` and `tools/cancel.py` both go through it), `tools/gated.py::_authorize` approval check (an approval without matching evidence is rejected), `core/ports.py::ConfirmationChannel`, `adapters/confirmation/*`. Model replay (`adapters/model_runtime/replay.py`) only calls the catalog handler for each recorded tool, so a replayed `confirm_booking` still reaches the channel; a recording holds tool inputs, never a decision, and a declining channel yields a declined outcome plus a `ReplayMismatch` (`tests/unit/test_model_recording_roundtrip.py`, [`docs/MODEL_REPLAY.md`](MODEL_REPLAY.md)) |
| 3 | Fingerprint check before every gated provider call | `tools/confirm.py` (`prepare`→`confirm` pair), `tools/gated.py::_authorize` approval check (the fingerprint the approver saw equals `fingerprint_of(subject)` for the object sent to the provider), `core/fingerprint.py` (`fingerprint`, `presented_payload_hash`) |
| 4 | Re-quote before confirm; drift threshold | `tools/confirm.py` (post-fingerprint, pre-gate) |
| 5 | Idempotency keys required | `core/ports.py::BookingProvider`, `tools/gated.py::run_gated` (claim, release, finalize), `adapters/state_store.py::claim_or_recall`, schema UNIQUE constraint |
| 6 | Four-row action log per gated action | `tools/gated.py::ActionRecorder` (every `requested` row gets an `outcome` row, also on an exception), `adapters/action_log.py`. The session-level `session_cost` row (`agent/session_cost.py`) has its own `action_id` and is not part of any gated action. The session-level `session_seal` row (`agent/session_seal.py`) likewise has its own `action_id`, carries no cost fields, and is not part of any gated action |
| 7 | Persistence split (SQLite vs JSONL) | `adapters/state_store.py`, `adapters/action_log.py` |
| 8 | PII redaction at the log boundary | `adapters/action_log.py::redact` (runs before the row is hash-chained in `JSONLActionLog.emit`, so `row_hash` is a digest of the already-redacted row and raw PII never reaches the hash input); `adapters/chat_history.py::write_chat_history` (`redact(..., names=True)` on every persisted chat message); `tools/discover.py` takes each stop (`formatted`, lat, lng) verbatim from the session geocode ledger (`tools/geocode_ledger.py`) by the `geocode_id` that `geocode_address` returned, so the discover requested row holds only ids + `party_size` and logged routes carry geocoder text + lat/lng only; tool error strings carry the exception type only. On the `sdk` runtime, Claude Code itself writes each session's transcript (raw chat text, addresses and names included) under its config dir (`$CLAUDE_CONFIG_DIR/projects/`, default `~/.claude/projects/`); after each turn `ClaudeAgentSdkRuntime` deletes, with `claude_agent_sdk.delete_session`, every transcript the session's turns created except the one the next turn resumes from (failed turns' forks included, their ids assigned before the turn starts), and `ClaudeAgentSdkRuntime.close` deletes that last one; every surface calls it at session end (REPL exit, scenario end, web eviction, web shutdown). **Accepted exception:** crash residue bounded to one transcript: at most one transcript when the process is killed between turns, plus the fork being written when it is killed mid-turn, and any other files Claude Code keeps in its own config dir. Reason: the SDK offers no supported way to turn session persistence off without losing the multi-turn `resume`, moving `CLAUDE_CONFIG_DIR` breaks the subscription login, and a `session_store` only adds a second copy; Claude Code's own `cleanupPeriodDays` setting eventually sweeps leftovers. Model recordings (`fixtures/model/**`) are a published artifact: `RecordingRuntime` stores port-level data only and refuses to write a recording that `scripts/check_secrets.py::scan_text` (token and PII patterns: email, phone, home-directory paths) matches; the pre-commit hook runs the same scan on them ([`docs/MODEL_REPLAY.md`](MODEL_REPLAY.md)) |
| 9 | Determinism in scenarios | `adapters/clock.py::FrozenClock`, `core/constants.py::MODEL_ID`, seeded RNGs |
| 10 | `Money(amount_cents, currency)`, never float | `core/types.py::Money` |
| 11 | ULIDs for all IDs | `core/ids.py` (generation and `SessionId` boundary validation), `core/paths.py` (path containment) |
| 12 | No `--no-verify` | `.claude/settings.json` deny list, pre-push hook |
| 13 | No `TODO`/`FIXME`/`XXX` in code | Ruff `FIX` rule, pre-commit |
| 14 | No `print()` outside CLI/web/scripts | Ruff `T20` rule |

## Type contracts (overview)

Authoritative definitions live in `src/agentic_cab/core/types.py`. The shapes
that the architecture leans on:

- **`Intent`** is a tagged union (today: `RideIntent`; the Zocdoc swap adds
  `AppointmentIntent`). `BookingProvider.supported_intent_kinds` routes intents
  to capable adapters.
- **`Option.details`** is a discriminated union (`kind` discriminator) so the
  agent prompt stays typed across intent variants.
- **`Draft`** carries `option_snapshot: Option` (frozen at prepare-time) and
  `fingerprint: str` (`sha256(canonical_json(option_snapshot))`). The
  fingerprint is the structural guard against mutation between prepare and
  confirm. A ride option carries its route in `RideOptionDetails.route`
  (`RideRoute`: pickup and dropoff as `RouteStop{formatted, lat, lng}`, `when`,
  `party_size`), copied from the intent by the provider at discover time, so
  the route is covered by the fingerprint. `Draft.intent_snapshot` is not
  fingerprinted; confirm rejects it unless it equals the route, then it feeds
  re-quote and the intent hash.
- **`Booking`** carries `summary: Option`, `events: list[BookingEvent]`, and
  an optional `cancellation: CancellationInfo`. UberSim sets `created_at` from its
  clock on confirmation. SQLite preserves it across updates so a fresh simulator
  can resume tracking. For providers that omit it, the store uses insertion time.
  The booking's `intent_hash`
  is not a field on the `Booking` model — it is persisted in SQLite against
  the booking row (written via `store.set_booking_intent_hash`) so the
  cross-session dedup path can look up active bookings by intent without
  touching the model surface.
- **`BookingStatus`** is the single status vocabulary, a `StrEnum` (members
  compare equal to, and serialise as, their string values): `requested` →
  `matched` → `driver_arriving` → `in_progress` → `completed`, plus `cancelled`
  and `failed`. `TERMINAL_STATUSES` is `{completed, cancelled, failed}`.
  `SqliteStateStore.get_booking` maps the retired words still in older rows
  (`confirmed` → `requested`, `driver_assigned` → `matched`, `en_route` /
  `arrived` → `driver_arriving`).
- **`CancelQuote(booking_id, fee, status_at_quote)` | `NotCancellable(booking_id,
  status_at_quote, reason)`** is what a cancel quote returns. Cancel eligibility
  and fees live in one place, `core/cancel_policy.py::quote_for_status`, used by
  both providers and so by `cancel_booking`: `requested` / `matched` free,
  `driver_arriving` $5.00, `in_progress` / `completed` not cancellable,
  `cancelled` / `failed` already terminal.
- **`Money(amount_cents: int, currency: str)`** — never floats (invariant 10).

## Core flow: `confirm_booking`

The gated tool is where most invariants compose. The algorithm
(`src/agentic_cab/tools/confirm.py`):

1. **Load draft.** Reject if unknown, expired, or already consumed
   (`consumed_at IS NOT NULL`). Drafts are single-use even though the
   idempotency key is the durable double-booking barrier.
2. **Recompute fingerprint** over `draft.option_snapshot`. Reject on mismatch
   (invariant 3).
   2a. **Intent/route agreement.** For a ride draft with a route, compare
   `intent_snapshot` pickup and dropoff (`formatted`, `lat`, `lng`), party size
   and `when` with `option_snapshot.details.route` by exact equality. On any
   mismatch reject with `intent_route_mismatch` before the re-quote, the
   idempotency claim and the gate; the `verified` row lists only the
   mismatched field names, never their values (invariants 2, 6, 8).
3. **Re-quote** via `provider.discover()`. If price drift exceeds
   `RE_QUOTE_DRIFT_THRESHOLD_CENTS`, re-prepare, save the new draft and return
   `price_changed` with `new_draft_id` and `new_price_cents` — the gate is never
   invoked at a stale price (invariant 4).
4. **Intent dedup.** Compute `intent_hash` over the user's stable intent
   (pickup, dropoff, 10-minute-bucketed `when`, party size, vehicle class). If
   an active booking exists for the same intent and no `intent_override_nonce`
   was supplied, short-circuit with `duplicate_intent` and surface the existing
   booking to the agent. No `executed` row follows (invariant 6).
5. **Derive idempotency key.** `confirm_idempotency_key = sha256(canonical_json(
   {intent_hash, generation, nonce, op:"confirm"}))`, where `generation` counts
   prior terminal bookings for this intent (lets the user legitimately re-book
   after a previous trip finishes). The key is invariant across `draft_id`
   regeneration and across process restarts — closing cross-session dedup
   (scenario `06_cross_session_dedup`).
6. **`run_gated`** (below) with the key, the verified draft and a
   `ConfirmationRequest`. The `summary` the
   human approves on is rendered by `confirm_summary(draft.option_snapshot)`
   from the fingerprinted snapshot only — never from `intent_snapshot`, tool
   args or the `prepare_booking` result. It is a `Confirm {title}?` header plus
   fixed labelled lines: `Pickup:` and `Dropoff:` (formatted text and
   coordinates), `Pickup time:`, `Party size:`, `Price:`. Control and
   line-separator characters in interpolated text become spaces, so injected
   text cannot forge a labelled line. If the policy escalates the ride, `run_gated`
   adds a last `Policy:` line of fixed text. After the `executed` row, confirm calls
   `store.consume_draft` and `store.set_booking_intent_hash`. A recall writes the
   intent hash again, in case the first call failed before reaching it. If the
   recalled booking has since ended (cancelled, completed or failed), writing the
   hash advances `generation`, and confirm runs `run_gated` again with the new key.
   The user is prompted and gets a new ride, never the old one reported as `confirmed`.

`cancel_booking` is one tool, two-phase under the hood: quote fee → gate on
fee → execute. Cancel keys are bound to `(booking_id, fee_cents, status_at_quote)`,
taken from the typed quote (`status_at_quote` as its plain string value; a
`NotCancellable` quote contributes `fee_cents=0`). It then calls `run_gated` with
either a `ConfirmationRequest` or, for a `NotCancellable` quote, a `Rejection`. Its
post-approval check re-reads the booking and re-quotes it. If the fee or status
changed, or the booking is gone, it rejects with `quote changed`. Otherwise the
re-read booking goes to `provider.cancel`. Its `fingerprint_of` is computed from the
re-read booking's id and the re-quote's fee and status, so the approval check compares
what the approver saw with the state actually being cancelled.

### Shared skeleton: `run_gated`

Both gated tools run inside an `ActionRecorder` and finish in
`tools/gated.py::run_gated`, which does this in order:

1. `store.claim_or_recall(key)`. A recalled key logs a `replayed=true` `executed`
   row and returns the stored booking. The original approval is canonical for the
   key, so there is no second prompt. The exception is a confirm whose recalled booking
   has ended: it starts again from this step with a new key.
2. If the tool passed a `Rejection`, reject. This comes before the next step so that
   cancelling a cancelled ride always says so, even if an unfinished claim exists.
3. If another call holds the claim, return `in_progress`: no prompt, no provider call.
4. `policy.evaluate(...)`. Reject on `deny`, with no prompt.
5. `channel.request(...)`. Reject on decline.
6. The tool's post-approval check, if any. Reject if it fails.
7. `policy.evaluate(...)` again, because spend can change while the prompt is open.
   Reject unless the result is `allow` or the same one the human was prompted under.
8. Approval check: prove approved == executed. The channel's `evidence` must be present,
   its `presented_payload_hash` must equal `presented_payload_hash(...)` of the request
   handed to the channel (after any `Policy:` line), and its `option_fingerprint` must
   equal that request's fingerprint and `fingerprint_of(subject)`, recomputed on the
   object the provider will get. Otherwise reject with `approval mismatch` and an
   `approval_check` of three booleans (`evidence_present`, `payload_hash_match`,
   `fingerprint_match`), and log the structlog warning `gated.approval_mismatch`. This
   check can only reject.
9. Log `verified(ok)`, with `checks.approval_fingerprint_match: true`, and call the
   provider.
10. `store.put_booking`, `store.finalize_idempotency`, then the `executed` row. Saving
   first means a later failure never loses a ride the provider has booked.
11. The tool's follow-up writes.

Only the call that created a claim releases it, and never after the provider has
returned:

| What happened | Claim | A retry with the same key |
|---------------|-------|---------------------------|
| Policy denied, before or after the prompt, or raised | Released | Is evaluated again, and prompts if the policy now permits it |
| User declined, or the post-approval check failed | Released | Prompts again |
| Gate raised, or the task was cancelled while it was open | Released | Prompts again |
| Provider call raised or was cancelled | Released | Prompts again and sends the provider the same key |
| Provider returned, but saving or finalizing failed | Kept, unfinished | Returns `in_progress`; a cancel whose booking was saved returns `already cancelled` |
| Failure after finalizing | Finalized | Confirm recalls the booking, or prompts for a new one if that booking has ended; cancel returns `already cancelled` |
| Process crashed before finalizing | Kept, unfinished | Returns `in_progress` |

An unfinished claim that is kept never expires. It stops blocking only when the key
changes: for a cancel, when the ride's status or fee changes.

Retrying after a provider exception is safe only if the provider honours
`idempotency_key`: a timeout can hide a call that succeeded, and the same key then
returns the same booking. The key must also stay the same. A "now" ride retried in a
later 10-minute bucket, or with a new nonce, gets a different key, so the provider
cannot recognise it as a retry.

`track_booking` is not gated, but it is not purely read-only. It loads the booking (an
unknown id is an error and never reaches the provider) and passes it to
`provider.track`. When the provider reports a status different from the stored one, it records the change through
`StateStore.update_booking_status` as a compare-and-set on the status it read, plus
one `booking_events` row `{"from": <status>, "to": <status>}` stamped by the
injected clock. A lost compare-and-set (a concurrent cancel won) is logged and does
not change the result. The action log still gets `requested` + `outcome` only. This
is what lets the `driver_arriving` fee apply in real flows (scenario
`07_track_then_cancel_fee`).
The gate summary (`cancel_summary`) is rendered from the stored `booking.summary`
snapshot — `Cancel {title}?`, then `Pickup:`, `Dropoff:`, `Pickup time:` and
`Party size:` from its route, then `Fee:` formatted with integer arithmetic only —
in the same labelled-line style as the confirm summary, with every interpolated
string collapsed to one line. A snapshot without a ride route (legacy rows,
non-ride details) shows a single `Route: unavailable` line instead and still goes
through the gate: rejecting would leave a real booking the user could never cancel.

### Policy

`adapters/policy/default.yaml` is the policy for every surface. A scenario YAML can
replace it with an inline `policy:` mapping (scenario `08_policy_denies_over_cap`).
An invalid policy fails at startup. The format, with every rule:

```yaml
policy_id: example
version: 1
currency: USD          # a ride priced in any other currency is denied
rules:                 # each rule is optional
  ride_spend_cap: {max_cents: 50000}
  daily_spend_cap: {max_cents: 100000, on_violation: escalate}
  surge_cap: {max_multiplier: 4.0}
  time_window: {start: "06:00", end: "22:00"}
  geofence: {min_lat: 37.6, max_lat: 37.9, min_lng: -122.6, max_lng: -122.3}
```

- **`on_violation`** is `deny` (the default) or `escalate`. One deny outranks any escalate.
- **`escalate`** means the human is still asked, and the prompt ends with a `Policy:` line
  giving the reasons. Nothing is approved automatically.
- **Cancels** go through the port but are always allowed: the rules limit new rides, and
  blocking a cancel would leave the user with a ride they cannot get out of.
- **`daily_spend_cap`** covers the whole instance for the current UTC day. Cancelled and
  failed rides do not count.
- **`surge_cap`** is also violated when the option has no surge multiplier.
- **`time_window`** applies to the pickup time in UTC. `end` is exclusive, and the window
  may wrap midnight. Quote the times, or YAML reads `22:00` as a number.
- **`geofence`** must contain both stops.

## Action log row shapes

Per-session JSONL at `logs/<session_id>.jsonl`. Every gated action emits four
rows linked by `action_id`; read-only tools emit `requested` + `outcome` only.

Every `verified` row names the policy in force: `policy_id`, `policy_version` and
`policy_hash`, a SHA-256 of the parsed policy, so an edit shows even if `version` was not
changed. `checks.policy` is the decision made before the prompt. It is absent when the
policy was not evaluated: early rejections and replays. `checks.policy_recheck` appears
only when the second evaluation rejected the action. A policy denial has no
`checks.confirmation`, because nobody was asked.

`verified.checks.confirmation` is the channel's `ConfirmationResult` verbatim.
`channel` is one of `cli` / `web` / `scripted`; `approver_id` is a
server-issued principal (a per-REPL ULID for the CLI, the session's
`principal_id` for the web, the constant `"scripted"` for scenarios) and is
`null` on decline or timeout. Neither is ever taken from client input or OS
identity.

`checks.confirmation.evidence` is the channel's `ConfirmationDetails`: what the approver
was shown, when, through which channel and by whom. `presented_payload_hash` is a SHA-256
of the canonical `ConfirmationRequest` handed to the channel (a channel may show only
part of it: the web prompt omits `displayed_price`); the summary itself, which holds route
stops, is hashed and never logged (invariant 8). `option_fingerprint` is the fingerprint
the approver saw, `displayed_price` the option price (confirm) or the quoted fee
(cancel), `presented_at` and `decided_at` come from the injected clock, and
`approver_id` is null unless approved. Evidence is recorded on declines and timeouts
too; only an approval must have it. A replayed action's `verified` row carries
`checks.idempotency: "recalled"` and no `confirmation`: the original approval is
canonical, and an auditor finds its evidence by joining on `executed.idempotency_key`
to the original `executed` row (`replayed: false`).

```json
// requested
{"ts":"...","session_id":"...","turn_id":"...","action_id":"...",
 "kind":"requested","tool":"confirm_booking","args":{...},"actor":"agent"}

// verified
{"ts":"...","action_id":"...","tool":"confirm_booking","kind":"verified",
 "policy_id":"default","policy_version":1,"policy_hash":"...",
 "checks":{"draft_found":true,"fingerprint_match":true,
           "requote_price_drift_cents":0,
           "policy":{"decision":"allow","reasons":[]},
           "confirmation":{"approved":true,"reason":"approved","approver":"cli-tty",
                           "approved_at":"...","approver_id":"<principal ULID>",
                           "channel":"cli",
                           "evidence":{"presented_payload_hash":"<sha256>",
                                       "option_fingerprint":"<sha256>",
                                       "displayed_price":{"amount_cents":1505,"currency":"USD"},
                                       "presented_at":"...","decided_at":"...",
                                       "channel":"cli","approver_id":"<principal ULID>"}},
           "approval_fingerprint_match":true},
 "result":"ok"}      // or "rejected" with "reason"

// executed
{"ts":"...","action_id":"...","tool":"confirm_booking","kind":"executed",
 "provider":"uber-sim","method":"confirm","idempotency_key":"...",
 "request":{...},"latency_ms":182,"replayed":false}

// outcome
{"ts":"...","action_id":"...","tool":"confirm_booking","kind":"outcome",
 "status":"confirmed","result":{"booking_id":"..."},"error":null,
 "llm_calls_since_last_action":[{...}],"cost_microcents_since_last_action":1125000}
```

`executed.latency_ms` is the provider call's duration on the injected
`Clock.monotonic_ns`, without the time spent waiting at the gate. On a replayed row
it is the time taken to recall the stored booking.

`verified.result == "rejected"` short-circuits — no `executed` row follows
(invariant 6). An action that raises before it is verified logs `requested` and
`outcome(error)` only. PII redaction (raw address text, phone, names) happens at the
log boundary in `adapters/action_log.py::redact` (invariant 8).

### `session_cost`: the session-level cost row (outside the four-row contract)

One more row kind exists, and it is **not** part of any gated action:

```json
// session_cost: at most one per session close
{"ts":"...","session_id":"...","action_id":"<fresh ULID>","kind":"session_cost",
 "reason":"repl_exit",   // or "scenario_end" / "web_evicted"
 "llm_calls_since_last_action":[{"provider":"anthropic","model":"...",
   "input_tokens":700,"output_tokens":70,"cache_read_input_tokens":0,
   "cache_creation_input_tokens":0,"cost_microcents":525000,
   "cost_basis":"billed"}],   // or "api_equivalent"
 "cost_microcents_since_last_action":525000}
```

- **When.** `agent/session_cost.py::emit_session_cost` drains the session's
  `CostMeter` at each of the three places a session ends: REPL exit
  (`composition.py::run_repl`, in a `finally`, so `/exit`, `/quit`, EOF and a
  crash all flush), scenario end (`scenarios/runner.py`, in the existing
  `finally`), and web session eviction (`web/app.py::_evict_stale_sessions`,
  idle and LRU paths, before the session record is dropped).
- **Empty meter, no row.** If nothing was recorded since the last gated drain,
  no row is written.
- **Unlinked `action_id`.** The row's `action_id` is a fresh ULID that no
  `requested` / `verified` / `executed` / `outcome` row ever shares, so every
  per-action reader (`scenarios/invariants.py`, the transcript renderer, replay,
  the web log pane) groups it alone and ignores it. Invariant 6 is unchanged:
  gated tools still emit exactly four rows and read-only tools two.
- **Same field names.** It reuses the outcome rows' cost field names, so summing
  `cost_microcents_since_last_action` over every row that has the field gives
  the session's total recorded spend.
  `tests/unit/test_cost_conservation.py` pins that the sum equals every call
  recorded and that no call appears on two rows.

### Tamper evidence: the hash chain and the `session_seal` row

Every persisted row carries two more fields, stamped by `JSONLActionLog.emit`
(`adapters/action_log.py`) using the pure functions in `core/audit_chain.py`:

- **`prev_hash`** is the previous row's `row_hash`. Row 1's `prev_hash` is the
  session's genesis hash, `sha256("agentic-cab-action-log:v1:" + session_id)`, which
  binds the chain to its session: a file copied or renamed to another session breaks
  at row 1.
- **`row_hash`** is `sha256` over the row's canonical JSON with `row_hash` itself
  removed. Canonical JSON here is sorted keys, `(",", ":")` separators, no ASCII
  escaping and **no Unicode normalisation**. It deliberately does not reuse
  `core/fingerprint.py::canonical_json`, which NFC-folds strings so equivalent
  addresses hash alike; that folding would let a code-point edit pass audit.

The order inside `emit` is fixed: `redact(row)`, normalise through
`json.loads(json.dumps(..., default=str))` so the hash covers exactly the persisted
shape, drop any caller-supplied `prev_hash`/`row_hash`, set `prev_hash`, compute
`row_hash`, append. The writer holds no file handle: under one process-wide lock it
reads the chain head from the file's last line on every emit. It never mutates the
caller's dict. A row that arrives after the seal is still appended, chained onto the
seal, so no audit record is lost (invariant 6): this happens when LRU eviction seals a
web session whose turn is still waiting on its provider call, and the provider's
`executed`/`outcome` rows land afterwards. The first such row logs
`action_log.emit_after_seal` (warning), and `make audit-verify` reports
`BROKEN ... row after seal`, so the anomaly stays visible instead of the booking
losing its audit trail.

A session ends with one seal row, written after `session_cost`:

```json
// session_seal: at most one per session, always the last row
{"ts":"...","session_id":"...","action_id":"<fresh ULID>","kind":"session_seal",
 "reason":"repl_exit",   // or "scenario_end" / "web_evicted" / "web_shutdown"
 "row_count":17,          // rows before the seal
 "final_hash":"<row_hash of the last pre-seal row>",
 "prev_hash":"...","row_hash":"..."}
```

`agent/session_seal.py::emit_session_seal` writes it (ports only, never raises,
failures go to structlog as `session_seal.emit_failed`; a session with no rows gets
no seal and no file). It seals a session at most once: if the log already holds a seal
row anywhere, even one followed by late rows, it writes nothing and logs
`session_seal.already_sealed`, so a second seal can never sit after a late row and
make it look like ordinary content. Like `session_cost`, its `action_id` is a fresh ULID shared by no
gated row, so invariant 6's per-action readers group it alone. The seal sites:

| Surface | Session end | Seal written |
|---|---|---|
| REPL | `composition.py::run_repl` `finally` (`/exit`, `/quit`, EOF, crash) | after `emit_session_cost`, `reason="repl_exit"` |
| Scenario | `scenarios/runner.py::run_scenario` inner `finally` | after `emit_session_cost`, `reason="scenario_end"` |
| Web, idle or LRU eviction | `web/app.py::_evict_session` | after `emit_session_cost`, `reason="web_evicted"` |
| Web, server shutdown | `web/app.py` lifespan `finally` | each live session, `reason="web_shutdown"`, before `deps.aclose()` |

**Verifier.** `make audit-verify SESSION=<id>` (`scripts/audit_verify.py`) walks the
file offline with `core/audit_chain.py::verify_chain` and names the first line that
fails: a blank or unparseable line, a foreign `session_id`, a `prev_hash` mismatch
(deletion, insertion or reordering), a `row_hash` mismatch (an edit), any row after
the seal, or a seal whose `final_hash`/`row_count` disagree with its position.

| Exit | Output | Meaning |
|---|---|---|
| 0 | `OK <n> rows, sealed, final_hash=<h>` | every row chains and the seal is consistent; `<h>` is the seal's own `row_hash` |
| 1 | `BROKEN at row <line>: <reason>` (or `no log at ...` on stderr) | first broken row, 1-based |
| 2 | usage / `invalid session_id` on stderr | the id is not a canonical ULID |
| 3 | `UNSEALED: chain intact through row <n>; trailing deletion cannot be ruled out` | no seal at the end |

**Threat model.** The chain is **tamper-evident, not tamper-proof**.

- Anyone with write access to the log file can rewrite the whole chain and a fresh
  seal, and the verifier will report `OK`. There is no external anchoring: no signing,
  no RFC 3161 timestamp, no published final hash, no WORM storage. Anchoring is out
  of scope.
- It does detect a partial edit, deletion, insertion or reordering of rows, a row
  appended after the seal, and a file moved or copied between sessions.
- A row after the seal is not always tampering: the writer itself appends late rows
  from an in-flight web turn on an evicted session rather than drop them. Such a log
  reports `BROKEN ... row after seal` and the app logged `action_log.emit_after_seal`
  when it happened; check that event before treating the break as an attack.
- Truncation is detectable only for sealed sessions. A process killed before its
  session end (SIGKILL, power loss) writes no seal and reports `UNSEALED`, which
  cannot be told apart from someone deleting the trailing rows and the seal.
- Logs written before the chain existed have no `prev_hash` and report broken at
  row 1. They are not migrated.
- One process owns a session's file. Writes to one session from more than one process
  are not supported (the lock is per process).

### What the cost fields mean

Cost fields on gated `outcome` rows (`llm_calls_since_last_action`,
`cost_microcents_since_last_action`, P8) do **not** report the cost of the
action they're attached to. The `CostMeter` is one per session, drained by the
gated tool's `ActionRecorder.outcome` and, at session close, by `session_cost`. So the
value on an outcome row is the cost of every model call recorded on this
session's meter since the previous drain — not "this action's cost" and not
"this turn's cost". It **over-counts** by including every conversational turn
since the last gated action (discovery chit-chat, re-quotes, clarifying
questions). And it **under-counts** by excluding the current turn's wrap-up
call — the model call made after the tool returns, which happens after
`ActionRecorder.outcome` has already drained the meter. That wrap-up call is no longer
lost: it is recorded on the next gated action's outcome row or, if none
follows, on the `session_cost` row at session close. It is still not
attributed to the action it wraps up. A reader must not treat this number as
the booking's cost; treat it as a rolling session-cost checkpoint that resets
on every gated action, with `session_cost` as the final checkpoint.

Each `LLMCall` names the runtime in `provider`: `"anthropic"` for the API
runtime, `"claude-agent-sdk"` for the SDK runtime, which records one call per
distinct assistant `message_id` from that message's usage. Every call is priced
with `core/pricing.py::price_call` in integer microcents, so the two runtimes'
rows compare directly, and the SDK's float `total_cost_usd` is never read.

Each `LLMCall` also carries `cost_basis`, which says what that number means:

- `"billed"`: money actually charged per token. The API runtime always stamps
  it, and so does the SDK runtime when `ANTHROPIC_API_KEY` is present
  (Claude Code then bills the key, not the login).
- `"api_equivalent"`: **notional**. The API list price applied to tokens a
  flat-rate Claude Code subscription consumed. It is useful to compare runs, but
  it is not an invoice.

`composition.py::build_model_runtimes` picks the basis (the key's presence is
checked, its value never read); the agent and tools never see it. The SDK's
per-message `output_tokens` is a streaming snapshot, so the SDK runtime takes
the turn's output total from `ResultMessage.usage` and applies the remainder to
the turn's final call. If that total cannot be met (calls already drained to an
outcome row are not rewritten), it logs `model_runtime.sdk.output_unreconciled`
with counts only.

These fields carry token counts and integer microcents only —
`LLMCall.latency_ms` is kept in memory on the meter and deliberately never
emitted. The honest reason is not reproducibility (emitted token counts and
cost are themselves per-run-variable, per invariant 9) — it's that wall-clock
latency is pure machine noise carrying no auditable signal, whereas token
counts and cost are the artifact under audit even though they vary run to run.

Outcome statuses emitted today (`outcome.status` in `confirm_booking` /
`cancel_booking`): `confirmed` and `cancelled` (happy paths), `rejected` (policy
denial, gate decline, fingerprint mismatch, draft expiry, etc.), `price_changed`, `in_progress`
(claim exists but was never finalised — process crash or concurrent retry),
`duplicate_intent`, `error` (the tool raised). `verified.result` uses a different vocabulary —
`"ok"` / `"rejected"`; the two layers are intentionally distinct (verified
records gate verdict, outcome records the tool's terminal state).

## Persistence split

Two durable surfaces, deliberately not merged:

- **SQLite (`<data dir>/state.db`)** holds anything that needs relational lookups
  or transactional guarantees: drafts, bookings, booking_events,
  idempotency_keys, pending_confirmations. The UNIQUE constraint on
  `idempotency_keys` is the load-bearing guarantee against double-bookings;
  keeping it in SQL means it survives crashes and is enforced by the
  database, not application code.
- **JSONL (`<log dir>/<session_id>.jsonl`, `<chat dir>/<session_id>.chat.jsonl`,
  geocode cache)** holds append-only audit artifacts. The geocode cache is
  read-only committed fixtures + writable cache under the data dir. Flat files because the audit story depends
  on being trivially `grep`-able, `tail -f`-able, and replayable without
  a database. The action log is an externally consumable surface — its
  format and flatness matter externally, not just internally.

Moving the action log into SQLite would lose this. The split is intentional
and described in `CLAUDE.md` invariant 7.

## See also

- [`docs/WRITEUP.md`](WRITEUP.md) — the production-readiness writeup.
- [`docs/PHASES.md`](PHASES.md) — phase contract.
- [`CLAUDE.md`](../CLAUDE.md) — invariants every session must respect.
