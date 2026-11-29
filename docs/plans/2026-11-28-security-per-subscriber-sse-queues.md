# Plan: per-subscriber SSE queues, ownership checks, bounded bus, no internal error text (#26)

risk: gate concurrency

This fits in 7 tasks. It needs no change to a gate, hook or invariant. The confirmation channel gets one delivery-only addition: it replays prompts that are still pending to a new subscriber. The y/n decision path (`request` / `resolve`), the approver identity and the one-pop semantics stay as they are.

One criterion is already met on `main`. #24 put `GET /events` and `GET /sessions/{id}/log` behind `_authorize`, which checks the `cab_session_<port>_<session_id>` HttpOnly cookie with `hmac.compare_digest`. The `_AUTH_ROUTES = ["chat", "events", "log"]` tests in `tests/unit/test_web_app_routes.py` already cover five cases: no cookie, wrong cookie, never-minted session, evicted session, and a cross-session cookie. This plan adds one regression test: a refused `/events` request creates no bus state.

## Goal

What is wrong in the web surface today:

- **One queue per session.** `SessionEventBus` in [`src/agentic_cab/web/sse.py`](../../src/agentic_cab/web/sse.py) keeps one `asyncio.Queue` per `session_id` in `_queues`. Two `EventSource` connections on one session compete for items on that queue, so each event reaches only one of them. That includes `pending_confirmation`. It happens with two tabs, and also when a reconnect overlaps a connection the server has not yet noticed is dead.
- **The bus map never shrinks.** `publish()` and `subscribe()` both call `_get_or_create`, and nothing removes an entry. Any publish to any id creates a queue, for example from the background chat task after its session is evicted, or from the startup flush for sessions from before a restart.
- **Exception text reaches the browser.** The background turn in [`src/agentic_cab/web/app.py`](../../src/agentic_cab/web/app.py) (`_run_turn`'s `except`) publishes `{"kind": "error", "message": str(exc)}`. The issue cites line 332, but the code is now near line 519. The confirmation 404 also interpolates `subject_id` into its `detail`. No handler exists for unhandled route exceptions, and no error carries a correlation id.

The fix:

- Each subscriber gets its own bounded queue, and `publish` fans out to all of them.
- A bus entry exists only while it has at least one subscriber.
- Every error the browser sees is a fixed message plus a ULID correlation id. The detail goes to structlog only.

## Acceptance criteria

- Each subscriber gets its own queue; two tabs on one session both receive every event.
- `/events` and `/sessions/{id}/log` require the session token from S6.
- Bus queues are removed when the last subscriber disconnects or the session is evicted; a test shows unknown session ids don't grow memory.
- Errors return a generic message plus a correlation id; detail goes to structlog only.

## Design notes

**Bus shape (`web/sse.py`)**

- `SessionEventBus._subs: dict[str, list[Subscription]]` replaces `_queues`.
- `bus.open(session_id) -> Subscription` is synchronous and registers the subscription immediately.
- `Subscription` is a context manager and an async iterator. `__exit__` calls `bus.close(sub)`. Iteration ends when it receives a private `_CLOSED` sentinel.
- `close(sub)` is idempotent. It removes the subscription and deletes the session key once the list is empty.
- `close_session(session_id)` closes every subscription on the session and deletes the key.
- `session_count()` and `subscriber_count(session_id)` are read-only accessors.
- `subscribe(session_id)` stays as a thin async-generator wrapper over `with self.open(...)`. Existing callers keep working: `tests/unit/test_web_confirmation_channel.py` uses it.

**`publish` never creates an entry.** With no subscribers it does nothing. It iterates over a `tuple(...)` snapshot, because an overflow can close a subscriber partway through.

**Bound and overflow**

- Each queue holds at most `_QUEUE_MAX = 256` rows.
- On overflow, the bus disconnects that subscriber. It drains the queue, enqueues `_CLOSED`, removes the subscriber, and logs `web.sse.subscriber_dropped`.
- Today the bus drops the oldest row instead. That is removed on purpose, because it could silently lose a `pending_confirmation`.
- After a disconnect, the browser's `EventSource` reconnects on its own, re-authorizes, and gets pending prompts replayed. The JSONL log stays the durable record.
- Bus keys are always a subset of live, authorized streams.

**Concurrency.** Everything runs on the single uvicorn event loop. `open`, `close`, `close_session` and `publish` are synchronous with no `await`, so check-then-act cannot interleave. Nothing in `src/` uses `to_thread` or `run_in_executor`.

**Pending replay keeps the gate reachable**

- The problem: with drop-when-no-subscriber, a prompt published during a reconnect gap would be lost. The human would only see a timeout, which is a safe denial but a regression.
- `WebConfirmationChannel` keeps the event dict it published for each pending `subject_id`. `pending_events()` returns copies of them. The entry is popped in `resolve()` and in `request()`'s `finally`.
- The `/events` stream opens its subscription, takes the `pending_events()` snapshot, yields it, then iterates the subscription. No `await` sits between open and snapshot, so nothing is missed or duplicated.
- Only the authorized session's own channel is read.

**Stream generator.** The `/events` route body becomes a module-level `_event_stream(bus, channel, session_id)` async generator: `with bus.open(...) as sub`, then the replay, then `async for`.

- When the client disconnects, sse-starlette cancels the generator, and the `with` block closes the subscription.
- Tests drive `_event_stream` directly with `anext` / `aclose`. This avoids the TestClient deadlock on SSE that `test_get_events_route_is_registered` describes.

**Eviction hook.** `_evict_stale_sessions` calls `_bus.close_session(sid)` next to each `del _sessions[sid]`, on both the idle rule and the LRU rule.

**Correlation ids**

- New `new_correlation_id()` in [`src/agentic_cab/core/ids.py`](../../src/agentic_cab/core/ids.py) returns a ULID.
- `create_app` gains `correlation_ids: Callable[[], str] = new_correlation_id`, injected the same way as `clock`. Tests pass a constant.

**Error surfaces (all in `web/app.py`)**

1. **Background turn failure.**
   - The SSE event becomes `{"kind": "error", "message": "internal error", "correlation_id": cid}`.
   - The log call becomes `_log.exception("web.chat.error", session_id=..., correlation_id=cid)`, which carries the traceback through `exc_info`.
2. **Unhandled route exceptions.**
   - `app.add_exception_handler(Exception, ...)` returns 500 `{"detail": "internal error", "correlation_id": cid}`.
   - It logs `web.unhandled_error` with the path, method and `exc_info`.
3. **Confirmation 404.** `detail` becomes the constant `"no pending confirmation"`.

`app.js` renders `"[error] internal error (ref <id>)"` with `textContent`.

## Invariants touched

- **1 — Layer direction.** All bus, channel and route changes stay in `web/`. `core/ids.py` gains one factory with no new imports. `web` → `core` is a downward edge.
- **2 — Structural confirmation gate.**
  - The channel still owns the y/n decision. `resolve()`'s signature, the approver and the single pop are unchanged.
  - Fan-out and replay only change who *sees* a prompt, and only streams that passed `_authorize` for the owning session can see one.
  - Tests pin all of the following:
    - two subscribers both get `pending_confirmation`;
    - one `resolve` succeeds and a second returns `False`;
    - `approver_id` is still the principal;
    - B's prompt never reaches A's stream;
    - a late subscriber gets the replayed prompt.
- **6 / 7 — Action log and persistence split.** Rows and JSONL are unchanged. The bus stays a real-time projection.
- **8 / 15 — No PII or secrets.** The token never enters bus events, error bodies or logs, and correlation ids are opaque. Tests assert that the exception text appears in neither the SSE payload nor the 500 body.
- **9 — Determinism.** Correlation ids are injected through `create_app`. There is no module-level randomness.
- **11 — IDs are ULIDs.** Correlation ids are ULIDs.
- **13 / 14.** No `TODO`. Logging goes through structlog only. New asserts carry `# noqa: S101 pytest assertion`.

## Tasks

### 1. Per-subscriber fan-out bus

- **Files:** `src/agentic_cab/web/sse.py`, `tests/unit/test_web_session_event_bus.py`
- **Failing tests first:**
  - `test_two_subscribers_on_one_session_both_receive_every_event`
  - `test_publish_with_no_subscribers_creates_no_entry`: publish to 1000 distinct ids, and `session_count() == 0`.
  - `test_closing_last_subscriber_removes_session_entry`
  - `test_close_session_ends_iteration_and_removes_entry`
  - `test_close_is_idempotent`
  - `test_overflow_disconnects_only_the_slow_subscriber`
  - Keep `test_two_subscribers_different_sessions_isolated`, rewritten to open the subscriptions first.
  - Delete `test_publish_then_subscribe_yields_row`, `test_overflow_drops_oldest` and `test_late_subscriber_misses_pre_subscription_rows`. They assert the buffering behaviour this task removes on purpose.
- **Then:** implement `Subscription`, `open`, `close`, `close_session`, the accessors and the `subscribe` wrapper. Update the module docstring.

### 2. Close bus entries on stream disconnect and session eviction

- **Files:** `src/agentic_cab/web/app.py`, `tests/unit/test_web_app_routes.py`
- **Failing tests first:**
  - Add an autouse fixture that monkeypatches `agentic_cab.web.app._bus` to a fresh `SessionEventBus()`, next to `_isolated_sessions`.
  - `test_event_stream_close_removes_bus_entry`:
    - mint a session and run `anext(_event_stream(...))` as a task;
    - wait until `subscriber_count(sid) == 1`, publish a row, and the task yields it;
    - `aclose()` the generator, and `session_count() == 0`.
  - `test_idle_eviction_closes_session_bus_entry` and `test_lru_eviction_closes_session_bus_entry`. Use the existing `FrozenClock` client and `_MAX_SESSIONS` patterns.
  - `test_unknown_session_ids_do_not_grow_bus_memory`:
    - `GET /events` for 50 never-minted ULIDs returns 403 every time;
    - publishing to those ids still leaves `session_count() == 0`.
  - Extend `test_startup_flushes_pending_confirmations` to assert `session_count() == 0` after startup.
- **Then:**
  - Extract `_event_stream`, with the replay added in Task 3. The route returns `EventSourceResponse(_event_stream(_bus, state.channel, session_id), ping=15)`, using the state `_auth` returned.
  - Add `_bus.close_session(sid)` at both eviction points.

### 3. Pending-confirmation replay for new subscribers

- **Files:** `src/agentic_cab/web/channel.py`, `src/agentic_cab/web/app.py`, `tests/unit/test_web_confirmation_channel.py`, `tests/unit/test_web_app_routes.py`
- **Failing tests first:**
  - `test_two_subscribers_both_see_pending_confirmation_and_one_approval_resolves`. Both subscribers get the event. The first `resolve` returns `True` and the second returns `False`. `approver_id` equals the principal.
  - `test_pending_events_cleared_on_resolve_and_timeout`
  - `test_event_stream_replays_pending_confirmation_to_late_subscriber`
  - `test_event_stream_never_replays_another_sessions_prompt`
- **Then:** add `_events` and `pending_events()` to the channel, and yield the snapshot first in `_event_stream`. `has_pending()` does not change.

### 4. Correlation id factory and DI

- **Files:** `src/agentic_cab/core/ids.py`, `src/agentic_cab/web/app.py`, `tests/unit/test_ids.py`
- **Failing tests first:**
  - `test_new_correlation_id_is_ulid`: it validates through `parse_session_id`, the same canonical ULID pattern.
  - `test_new_correlation_ids_are_distinct`
- **Then:** add `new_correlation_id()`, and add the `correlation_ids` parameter to `create_app`.

### 5. Generic error for failed chat turns

- **Files:** `src/agentic_cab/web/app.py`, `src/agentic_cab/web/static/app.js`, `tests/unit/test_web_app_routes.py`
- **Failing tests first:**
  - `test_chat_turn_failure_publishes_generic_error_with_correlation_id`:
    - build the app with `create_app(..., correlation_ids=lambda: _ulid(99))`, mint a session, and open a subscription;
    - patch `agentic_cab.web.app.run_turn` to raise `RuntimeError("internal-detail-x")`, and patch `Anthropic`;
    - `POST /chat`;
    - the row equals `{"kind": "error", "message": "internal error", "correlation_id": _ulid(99)}`, and `"internal-detail"` is not in `json.dumps(row)`;
    - `structlog.testing.capture_logs()` shows `web.chat.error` with the same `correlation_id`.
  - `test_app_js_error_branch_renders_correlation_id`: a source assertion, matching the existing `test_app_js_*` tests.
- **Then:** replace the `except` body, and update the `error` branch in `app.js`.

### 6. Generic 500 handler and constant 404

- **Files:** `src/agentic_cab/web/app.py`, `tests/unit/test_web_app_routes.py`
- **Failing tests first:**
  - `test_unhandled_route_error_returns_generic_500_with_correlation_id`:
    - patch `JSONLActionLog.read` to raise `RuntimeError("internal-detail-x")`;
    - `GET /sessions/{sid}/log` with `raise_server_exceptions=False` returns 500 with body `{"detail": "internal error", "correlation_id": _ulid(99)}`;
    - `"internal-detail"` is not in the response text;
    - `web.unhandled_error` is logged with the same id.
  - `test_confirmation_404_does_not_echo_subject_id`. This updates `test_session_scoped_confirmation_returns_404_when_no_pending` if that test asserts the old text.
- **Then:** register the handler inside `create_app` so it closes over `correlation_ids`, and make the 404 detail a constant.

### 7. Docs and full verification

- **Files:** [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md) ("Web session authentication" and the Web row of the runtime topology table), [`docs/FOLLOWUPS.md`](../FOLLOWUPS.md)
- **Failing test first:** `test_architecture_doc_describes_sse_fanout_and_error_contract`. It asserts that `per-subscriber`, `correlation_id` and `close_session` appear in the doc, in the style of `test_architecture_doc_names_host_and_origin_checks`.
- **Then:**
  - Document in ARCHITECTURE:
    - per-subscriber fan-out, the queue bound and disconnect-on-overflow;
    - pending replay;
    - cleanup on disconnect and on eviction;
    - the error contract.
  - Update the FOLLOWUPS entry about the startup flush: the flush now publishes into an empty bus and creates no entry.
  - Add a FOLLOWUPS entry: tool `outcome` rows can carry exception text in `error`. Only the owning session sees them (through SSE and `/log`). Redacting them would touch the audit trail.
  - Run `make verify` and make sure it is green.

## Out of scope

- A `confirmation_resolved` broadcast that hides a stale modal in a second tab. A click there gets the existing harmless 404. Possible follow-up.
- A cap on subscribers per session. Only the authenticated owner can open streams, and each queue is bounded.
- Redacting `error` fields inside action-log rows (invariant 6). Recorded as a follow-up in Task 7.
- Restart recovery of pending confirmations or persisted tokens. An existing follow-up covers it.
- Counting an open SSE stream as session activity for the idle TTL.
- FastAPI 422 validation bodies, which echo client input and not internal state.
- Multi-worker SSE.
- Any change to `tools/`, the invariants in [CLAUDE.md](../../CLAUDE.md), hooks or CI.

## Self-check

Every acceptance criterion maps to a task:

- **Each subscriber has its own queue, and two tabs both receive every event:** Task 1 (bus-level fan-out test) and Task 3 (two subscribers both get `pending_confirmation`, plus replay for a late subscriber).
- **`/events` and `/log` require the session token:** already enforced by #24 and covered by the existing `_AUTH_ROUTES` tests. Task 2 adds that a refused `/events` creates no bus state.
- **Queues are removed on last disconnect or eviction, and unknown ids do not grow memory:** Task 1 (last close removes the key, and publish creates nothing) and Task 2 (stream close, idle and LRU eviction, and the 50-unknown-id test showing `session_count() == 0`).
- **Generic message plus correlation id, with detail in structlog only:** Task 4 (id factory and DI), Task 5 (chat-turn SSE error) and Task 6 (500 handler and constant 404). Each test asserts the exception text is absent from what the browser receives and present in structlog under the same id.
