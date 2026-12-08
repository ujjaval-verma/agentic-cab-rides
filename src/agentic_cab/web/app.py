"""FastAPI application factory for the agentic-cab-rides web surface.

Routes:
  GET  /                                   → index.html (chat + log pane)
  GET  /static/{path}                     → static files
  POST /sessions                          → mint a session ULID + its token cookie
  POST /chat                              → drive one agent turn; results stream via SSE
  GET  /events?session_id=...             → SSE stream of action-log + confirmation events
  POST /sessions/{id}/confirmations/{sid} → resolve a pending confirmation in that session
  GET  /sessions/{id}/log                 → raw JSONL action-log for the session

Auth: POST /sessions sets an HttpOnly, SameSite=Strict, Max-Age-bounded cookie
`cab_session_<port>_<session_id>` holding a 256-bit server-minted token (and
expires this instance's cookies of sessions already evicted; the port keeps two
instances on one host, which share a cookie jar, apart). Every other
session route (chat, events, confirmations, log) requires it; unknown, evicted,
or mismatched sessions get an identical 403. The approver identity is the
session's server-minted `principal_id`, never a request field.

Host: `TrustedHostMiddleware` refuses (400) any request whose `Host` is not
loopback, so a DNS-rebinding page cannot reach any route.

Origin: `SameOriginMiddleware` (web/origin.py) refuses (403) any POST/PUT/
PATCH/DELETE whose `Origin` is present and not this server's own origin, so a
page on another localhost port cannot drive /chat or approve a confirmation.

Errors: a failed chat turn (SSE `error` event) and any unhandled route
exception (500) carry only `"internal error"` plus a ULID `correlation_id`; the
exception detail is logged to structlog under that id and never sent.

State: everything lives on the app, so two `create_app()` instances share
nothing. `app.state.sessions` (the session registry) and `app.state.bus` (the
SSE bus) exist from construction. The lifespan builds `app.state.deps` once
(`composition.build_web_dependencies`): the store, HTTP client, geocoder,
model runtime source and action log every session's turns share (each
session holds its own `ModelRuntime`). On shutdown it
seals each live session's action log, then closes them
(`WebDependencies.aclose`). No route builds any of these per
request.

Layer: web/* may import from composition, agent/, tools/, adapters/. Nothing in
agent/, tools/ or adapters/ may import from here (invariant 1). Per-session sim,
meter and geocode ledger come from `composition.new_web_session_adapters`, the
shared dependencies from `composition.build_web_dependencies`, and the tool
definitions and handlers from `tools/catalog.py`. Each session's
`WebConfirmationChannel` is built here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agentic_cab.adapters.clock import SystemClock
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.agent.loop import run_turn
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.agent.session_seal import emit_session_seal
from agentic_cab.composition import (
    ModelRuntimes,
    WebDependencies,
    build_web_dependencies,
    new_web_session_adapters,
)
from agentic_cab.core.ids import (
    SessionId,
    new_correlation_id,
    new_principal_id,
    new_session_id,
    new_turn_id,
)
from agentic_cab.core.ports import ActionLog, Clock, ModelRuntime
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.tools.catalog import build_handlers, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.web.channel import WebConfirmationChannel
from agentic_cab.web.origin import SameOriginMiddleware
from agentic_cab.web.sse import SessionEventBus

_log = structlog.get_logger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"

# Host header allowlist. A DNS-rebinding page reaches this server under its own
# hostname, so anything other than loopback (or the configured bind host) is
# refused with 400 before any route runs.
_DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost")
# Fallback for the bind host when `create_app` is built by `uvicorn --factory`,
# which cannot pass arguments to the factory.
_BIND_HOST_ENV = "AGENTIC_CAB_WEB_HOST"
# All-interfaces bind addresses name no host a browser would send, so they add
# nothing to the allowlist (and never widen it).
_ALL_INTERFACES_BIND_HOSTS = frozenset({"0.0.0.0", "::", ""})  # noqa: S104 matched to exclude, never bound


def _allowed_hosts(bind_host: str | None) -> list[str]:
    """Loopback plus the configured bind host (argument first, then env var).

    `"*"` would switch the Host check off, so it is refused outright.
    """
    host = bind_host if bind_host is not None else os.environ.get(_BIND_HOST_ENV)
    allowed = list(_DEFAULT_ALLOWED_HOSTS)
    if host is None:
        return allowed
    host = host.strip()
    if "*" in host:
        raise ValueError(f"wildcard bind host {host!r} would disable the Host check")
    if host not in _ALL_INTERFACES_BIND_HOSTS and host not in allowed:
        allowed.append(host)
    return allowed


# ---------- Request / Response models ----------


class ChatRequest(BaseModel):
    session_id: SessionId
    message: str


class ConfirmationRequest(BaseModel):
    """Decision only. Extra fields (e.g. a client-sent `approver`) are ignored."""

    approved: bool


# Bounded per-session state, held on `app.state.sessions` (one registry per app,
# beside that app's `app.state.bus`).
#
# One dict, one lifetime, one eviction point. Five parallel dicts keyed
# identically by session_id would make partial eviction a live hazard —
# evicting four of five could leave a session holding a stale meter or a
# stale option cache, a subtler bug than the leak itself.
_SESSION_IDLE_TTL = timedelta(hours=1)
_MAX_SESSIONS = 64
# Absolute browser-side lifetime of a `cab_session_<port>_<id>` cookie. Not the idle
# TTL: the server-side TTL slides on every authorized request, but the cookie is
# only set once at mint, so a 1-hour cookie would 403 a session still in active
# use (the client has no re-mint path). A working day is long enough for any
# real session and short enough that a long-lived browser does not keep cookies
# forever; stale cookies within the window are expired by the POST /sessions
# sweep (see `_expire_dead_session_cookies`).
_SESSION_COOKIE_MAX_AGE = timedelta(hours=8)


@dataclass
class _SessionState:
    """Everything one browser session needs, created together and evicted together.

    The sim adapter carries in-memory state (option cache, intent cache, the
    surge re-quote flag) that must survive across web turns within a process —
    otherwise a fresh adapter on every POST /chat sees an empty option cache
    and `prepare_booking(option_id=…)` raises `unknown option_id`. The meter
    must be the same instance `run_turn` fills and the gated tools drain (P8).
    The geocode ledger likewise outlives each turn's handler rebuild, so a
    geocode_id minted in one turn resolves in discover_options in the next.
    The model runtime is the session's own (an SDK runtime holds the session's
    Claude Code resume pointer), reused by every turn of this session.
    """

    channel: WebConfirmationChannel
    turn_id_ref: list[str]
    history: list[dict[str, Any]]
    sim: UberSimAdapter
    meter: InMemoryCostMeter
    geocodes: GeocodeLedger
    model_runtime: ModelRuntime
    last_used_at: datetime
    # Opaque server-issued approver identity (a ULID). Safe to log: an identifier,
    # not a credential. The channel records it as `approver_id` on approval.
    principal_id: str
    # Session bearer secret, delivered only via an HttpOnly cookie. Never logged,
    # never returned in a body, never in repr (invariant 15).
    token: str = field(repr=False)


# One app's session registry (`app.state.sessions`), keyed by session id.
SessionRegistry = dict[str, _SessionState]

_TOKEN_BYTES = 32  # 256 bits → 43 urlsafe-base64 chars


_SESSION_COOKIE_BASE = "cab_session_"
# Shared by set and delete: a browser only drops a cookie when the deletion
# matches the name and path it was set with; the flags stay identical too.
_SESSION_COOKIE_ATTRS: dict[str, Any] = {"path": "/", "httponly": True, "samesite": "strict"}


def _session_cookie_prefix(web_port: int) -> str:
    """Per-instance cookie prefix, `cab_session_<port>_`.

    Browsers do not separate cookies by port, so two instances on one host see
    each other's cookies. The port keeps each instance to its own names; the
    trailing `_` stops port 80 from matching port 8000's cookies.
    """
    return f"{_SESSION_COOKIE_BASE}{web_port}_"


def _session_cookie_name(prefix: str, session_id: str) -> str:
    """One cookie per session so two open tabs never overwrite each other's token."""
    return f"{prefix}{session_id}"


def _expire_dead_session_cookies(
    request: Request, response: Response, *, prefix: str, sessions: SessionRegistry
) -> None:
    """Tell the browser to drop cookies for sessions the server no longer holds.

    HttpOnly cookies are invisible to page JS, so the client cannot clean up
    after itself; without this, every reload adds a cookie that rides on every
    request until the header outgrows the server's limit. Cookies of live
    sessions (other open tabs) are left alone. Only names under this instance's
    prefix are touched, so another instance's cookies survive; the value is
    never read.
    """
    for name in request.cookies:
        if name.startswith(prefix) and name.removeprefix(prefix) not in sessions:
            response.delete_cookie(key=name, **_SESSION_COOKIE_ATTRS)


def _create_session(
    session_id: str,
    *,
    sessions: SessionRegistry,
    bus: SessionEventBus,
    store: SqliteStateStore,
    clock: Clock,
    model_runtimes: ModelRuntimes,
) -> _SessionState:
    """Create the full per-session state record and register it in `sessions`.

    One constructor owns all members so a session's state is never partially
    initialized or partially evicted. Mints the session's bearer token and its
    approver principal; both are server-issued, never client-supplied. The
    session's own `WebConfirmationChannel` publishes into the app's `bus`.
    """
    principal_id = new_principal_id()
    adapters = new_web_session_adapters(clock=clock, model_runtimes=model_runtimes)
    state = _SessionState(
        channel=WebConfirmationChannel(
            bus=bus,
            session_id=session_id,
            principal_id=principal_id,
            store=store,
            clock=clock,
        ),
        turn_id_ref=[new_turn_id()],
        history=[],
        sim=adapters.sim,
        meter=adapters.meter,
        geocodes=adapters.geocodes,
        model_runtime=adapters.model_runtime,
        last_used_at=clock.now(),
        principal_id=principal_id,
        token=secrets.token_urlsafe(_TOKEN_BYTES),
    )
    sessions[session_id] = state
    return state


_FORBIDDEN = "forbidden"
# The only error text the browser ever sees for a server-side failure; the
# detail is logged under the correlation id returned alongside it.
_INTERNAL_ERROR = "internal error"
_NO_PENDING_CONFIRMATION = "no pending confirmation"


def _authorize(
    request: Request,
    session_id: str,
    *,
    sessions: SessionRegistry,
    clock: Clock,
    cookie_prefix: str,
) -> _SessionState:
    """Look up the caller's session (never creating one) and touch it, or 403.

    Unknown/evicted session, missing cookie, and wrong cookie all produce the
    same 403 so the response never reveals which session ids exist. Evicted
    sessions are never revived — the client must POST /sessions again.
    """
    presented = request.cookies.get(_session_cookie_name(cookie_prefix, session_id))
    state = sessions.get(session_id)
    if (
        state is None
        or presented is None
        or not hmac.compare_digest(presented.encode(), state.token.encode())
    ):
        raise HTTPException(status_code=403, detail=_FORBIDDEN)
    state.last_used_at = clock.now()
    return state


def _evict_session(
    sid: str,
    *,
    sessions: SessionRegistry,
    bus: SessionEventBus,
    clock: Clock,
    log: ActionLog,
    reason: Literal["idle", "lru"],
) -> None:
    """Drop one session: record its meter tail, seal its log, then remove its state.

    The `session_cost` row is emitted first, while the session's meter is still
    reachable — eviction is the web's session end, so calls made after the last
    gated drain would otherwise be lost with the record. The `session_seal` row
    follows, so it is the file's last row. Neither emit raises, so a broken log can
    neither leave the session half-evicted nor fail the unrelated request whose
    sweep triggered this.
    """
    emit_session_cost(
        meter=sessions[sid].meter, log=log, clock=clock, session_id=sid, reason="web_evicted"
    )
    emit_session_seal(log=log, clock=clock, session_id=sid, reason="web_evicted")
    # End the runtime's session (the SDK runtime deletes its transcripts). Never raises.
    sessions[sid].model_runtime.close()
    del sessions[sid]
    bus.close_session(sid)
    _log.info("web.session.evicted", session_id=sid, reason=reason)


def _evict_stale_sessions(
    clock: Clock, *, sessions: SessionRegistry, bus: SessionEventBus, log: ActionLog
) -> None:
    """Bound one app's session registry: idle TTL, then a hard LRU cap.

    A session whose `WebConfirmationChannel` still holds an unresolved pending
    confirmation is pinned — never evicted by either rule — so a human waiting
    at the gate is never stranded. Pending confirmations carry their own
    `expires_at`, so a pinned session cannot pin memory indefinitely.

    Each evicted session's remaining meter contents go to `log` as one
    `session_cost` row (none if the meter is empty). `log` is required, not
    defaulted, so no caller can silently skip the drain.
    """
    now = clock.now()

    idle_ids = [
        sid
        for sid, state in sessions.items()
        if now - state.last_used_at > _SESSION_IDLE_TTL and not state.channel.has_pending()
    ]
    for sid in idle_ids:
        _evict_session(sid, sessions=sessions, bus=bus, clock=clock, log=log, reason="idle")

    overflow = len(sessions) - _MAX_SESSIONS
    if overflow > 0:
        evictable = sorted(
            ((sid, state) for sid, state in sessions.items() if not state.channel.has_pending()),
            key=lambda item: item[1].last_used_at,
        )
        for sid, _state in evictable[:overflow]:
            _evict_session(sid, sessions=sessions, bus=bus, clock=clock, log=log, reason="lru")

        remaining_overflow = len(sessions) - _MAX_SESSIONS
        if remaining_overflow > 0:
            _log.warning(
                "web.session.cap_exceeded_pinned",
                overflow=remaining_overflow,
            )


async def _event_stream(
    bus: SessionEventBus, channel: WebConfirmationChannel, session_id: str
) -> AsyncGenerator[dict[str, str], None]:
    """Body of `GET /events` for an already-authorized session.

    The subscription is registered before the first await and closed when the
    generator ends — sse-starlette cancels it on client disconnect — so the bus
    entry lives exactly as long as the stream.

    Prompts still pending on this session's own channel are replayed first, so
    one published while no stream was open (reconnect gap, new tab) is not
    lost. Open and snapshot happen with no await between them: a prompt is
    either in the snapshot or queued on the subscription, never both or neither.
    """
    with bus.open(session_id) as sub:
        for event in channel.pending_events():
            yield {"data": json.dumps(event, default=str)}
        async for row in sub:
            yield {"data": json.dumps(row, default=str)}


# ---------- App factory ----------


def _publish_pending_confirmations(
    store: SqliteStateStore, bus: SessionEventBus, *, clock: Clock
) -> None:
    """Re-publish pending confirmations that survived a prior process crash.

    Each goes to its original session's SSE channel (keyed by `session_id`,
    not `subject_id`) so a reloaded browser tab can render the modal. Rows written in an
    older request shape are purged first: no channel can answer them any more.
    """
    store.purge_undecodable_pending_confirmations()
    for record in store.list_pending_confirmations(now=clock.now()):
        req = record.request
        _log.info(
            "web.startup.flush_pending_confirmation",
            session_id=record.session_id,
            subject_id=req.subject_id,
        )
        bus.publish(
            record.session_id,
            {
                "kind": "pending_confirmation",
                "subject_id": req.subject_id,
                "subject_kind": req.subject_kind,
                "summary": req.summary,
                "fingerprint": req.fingerprint,
                "expires_at": req.expires_at.isoformat(),
            },
        )


def create_app(
    *,
    data_dir: Path | None = None,
    log_dir: Path | None = None,
    geocode_fixtures_dir: Path | None = None,
    clock: Clock | None = None,
    bind_host: str | None = None,
    settings: RuntimeSettings | None = None,
    correlation_ids: Callable[[], str] = new_correlation_id,
    model_runtimes_factory: Callable[[], ModelRuntimes] | None = None,
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> FastAPI:
    """Create and return the FastAPI application.

    Paths come from `settings` (else `RuntimeSettings.from_env(os.environ)`, read
    here at call time); the explicit path kwargs win over both, so tests can
    isolate filesystem state. `clock` is injectable too — production wiring
    defaults to `SystemClock`, and tests inject a `FrozenClock` to drive
    session-eviction timing without sleeping (CLAUDE.md invariant 9).
    `bind_host` (else `AGENTIC_CAB_WEB_HOST`) joins loopback on the Host
    allowlist; all-interfaces addresses add nothing and `"*"` raises `ValueError`.
    `correlation_ids` mints the id returned with every generic error (and logged
    with its detail); tests inject a constant.

    `model_runtimes_factory` and `http_client_factory` are called once, in the
    lifespan, to build the app's model runtime source and shared HTTP client
    (`None` means the runtime `AGENTIC_CAB_MODEL_RUNTIME` selects, and
    `httpx.AsyncClient(timeout=10)`); tests inject stubs. Each session gets
    its own runtime; every model call is awaited inside the turn's background
    task, so none blocks the event loop.
    """
    _hosts = _allowed_hosts(bind_host)
    _settings = (settings or RuntimeSettings.from_env(os.environ)).with_overrides(
        data_dir=data_dir, log_dir=log_dir, geocode_fixtures_dir=geocode_fixtures_dir
    )
    _data_dir = _settings.data_dir
    _log_dir = _settings.log_dir
    _clock: Clock = clock or SystemClock()
    _cookie_prefix = _session_cookie_prefix(_settings.web_port)

    def _auth(request: Request, session_id: str) -> _SessionState:
        return _authorize(
            request,
            session_id,
            sessions=app.state.sessions,
            clock=_clock,
            cookie_prefix=_cookie_prefix,
        )

    def _deps() -> WebDependencies:
        """The dependencies the running lifespan built for this app."""
        return app.state.deps

    def _evict_stale() -> None:
        """Run the eviction sweep; tails go to the app's one action log, per session file."""
        _evict_stale_sessions(
            _clock, sessions=app.state.sessions, bus=app.state.bus, log=_deps().action_log
        )

    _data_dir.mkdir(parents=True, exist_ok=True)
    _log_dir.mkdir(parents=True, exist_ok=True)

    @contextlib.asynccontextmanager
    async def _lifespan(a: FastAPI) -> AsyncGenerator[None, None]:
        """Build the app's shared dependencies, flush pending prompts, close all on shutdown."""
        deps = build_web_dependencies(
            _settings,
            http_factory=http_client_factory,
            model_runtimes_factory=model_runtimes_factory,
        )
        a.state.deps = deps
        try:
            _publish_pending_confirmations(deps.store, a.state.bus, clock=_clock)
            yield  # app runs here
        finally:
            # Shutdown ends every live session: seal each one's hash chain (a no-op
            # for a session with no rows), then close its runtime (the SDK runtime
            # deletes its transcripts). Neither raises.
            for sid, state in list(a.state.sessions.items()):
                emit_session_seal(
                    log=deps.action_log, clock=_clock, session_id=sid, reason="web_shutdown"
                )
                state.model_runtime.close()
            await deps.aclose()

    app = FastAPI(title="Agentic Cab Rides", lifespan=_lifespan)
    # Per-app session registry and SSE bus, set at construction so they exist
    # before (and outside) the lifespan; two apps in one process share neither.
    app.state.sessions = SessionRegistry()
    app.state.bus = SessionEventBus()
    # Order matters: the last middleware added is the outermost. The Host check
    # must run first (a foreign Host gets 400) because the Origin check trusts
    # `Host` to define the server's own origin.
    app.add_middleware(SameOriginMiddleware)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=_hosts,
        www_redirect=False,
    )

    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        """Any exception a route did not handle: generic 500 body, detail to structlog."""
        cid = correlation_ids()
        _log.error(
            "web.unhandled_error",
            path=request.url.path,
            method=request.method,
            correlation_id=cid,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=500, content={"detail": _INTERNAL_ERROR, "correlation_id": cid}
        )

    app.add_exception_handler(Exception, _unhandled_error)

    # Mount static files (CSS, JS) — served under /static/
    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # ---------- Routes ----------

    @app.get("/")
    async def index() -> FileResponse:
        index_path = _STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="index.html not found")
        return FileResponse(str(index_path))

    @app.get("/events")
    async def events(session_id: SessionId, request: Request) -> EventSourceResponse:
        """SSE stream of action-log rows and pending_confirmation events.

        Authorized before any stream opens; EventSource sends the same-origin
        session cookie automatically, so the token never rides in the URL.
        """
        state = _auth(request, session_id)
        _log.info("web.events.subscribe", session_id=session_id)
        # ping=15 sends a `: ping` comment every 15s so browsers / proxies / OS
        # idle timers don't kill the stream when the agent is quiet. ping=0
        # disabled this and surfaced as spurious "connection lost" banners.
        return EventSourceResponse(_event_stream(app.state.bus, state.channel, session_id), ping=15)

    @app.post("/sessions")
    async def create_session(request: Request) -> JSONResponse:
        """Mint a server-side session ULID, its state, and its bearer-token cookie.

        The token travels only in an HttpOnly, SameSite=Strict cookie scoped to
        this session id and bounded by `_SESSION_COOKIE_MAX_AGE`; the body
        carries `session_id` alone. Cookies of sessions already evicted are
        expired in the same response.
        """
        _evict_stale()
        session_id = new_session_id()
        state = _create_session(
            session_id,
            sessions=app.state.sessions,
            bus=app.state.bus,
            store=_deps().store,
            clock=_clock,
            model_runtimes=_deps().model_runtimes,
        )
        _log.info("web.session.created", session_id=session_id)
        response = JSONResponse({"session_id": session_id})
        _expire_dead_session_cookies(
            request, response, prefix=_cookie_prefix, sessions=app.state.sessions
        )
        response.set_cookie(
            key=_session_cookie_name(_cookie_prefix, session_id),
            value=state.token,
            max_age=int(_SESSION_COOKIE_MAX_AGE.total_seconds()),
            **_SESSION_COOKIE_ATTRS,
        )
        return response

    @app.post("/chat")
    async def chat(body: ChatRequest, request: Request) -> JSONResponse:
        """Drive one agent turn and stream tool outcomes via SSE.

        Returns 200 immediately; actual results arrive on the SSE channel.
        The turn runs in a background task so the response returns promptly.
        Sessions are never created here — only POST /sessions mints them.
        """
        session_id = body.session_id
        clock = _clock

        # Bound session memory before this session's own state is touched; an
        # evicted session is then rejected by _authorize rather than revived.
        _evict_stale()
        state = _auth(request, session_id)
        _log.info("web.chat", session_id=session_id)
        bus: SessionEventBus = app.state.bus
        deps = _deps()

        # The app's one log; it routes each row to logs/<row session_id>.jsonl.
        action_log = deps.action_log
        sim = state.sim
        channel = state.channel
        meter = state.meter

        turn_id_ref = state.turn_id_ref
        turn_id_ref[0] = new_turn_id()

        history = state.history

        # Wrap action_log to also publish each row to the SSE bus.
        _sid_cap = session_id  # capture for the closure

        class _BusActionLog:
            def emit(self: _BusActionLog, row: dict[str, Any]) -> None:
                action_log.emit(row)
                bus.publish(_sid_cap, row)

            def read(self: _BusActionLog, sid: str) -> list[dict[str, Any]]:
                return action_log.read(sid)

        bus_log = _BusActionLog()

        handlers = build_handlers(
            sim=sim,
            store=deps.store,
            log=bus_log,  # type: ignore[arg-type]
            clock=clock,
            policy=deps.policy,
            channel=channel,
            geocoder=deps.geocoder,
            geocodes=state.geocodes,
            meter=meter,
            session_id=session_id,
            turn_id_ref=turn_id_ref,
        )

        async def _run_turn() -> None:
            try:
                text, new_history = await run_turn(
                    state.model_runtime,
                    user_message=body.message,
                    history=history,
                    tools=tool_defs(),
                    handlers=handlers,
                    meter=meter,
                    clock=clock,
                )
                state.history = new_history
                # Publish the final agent reply as an SSE event.
                bus.publish(session_id, {"kind": "agent_reply", "text": text})
            except Exception:
                # The browser gets a fixed message plus an opaque id; the
                # exception detail and traceback go to structlog only.
                cid = correlation_ids()
                _log.exception("web.chat.error", session_id=session_id, correlation_id=cid)
                bus.publish(
                    session_id,
                    {"kind": "error", "message": _INTERNAL_ERROR, "correlation_id": cid},
                )

        # Keep a reference so the task isn't garbage-collected before it completes.
        _task = asyncio.create_task(_run_turn())
        _task.add_done_callback(lambda t: _log.debug("web.chat.task.done", exc=t.exception()))
        return JSONResponse({"status": "ok", "session_id": session_id})

    @app.post("/sessions/{session_id}/confirmations/{subject_id}")
    async def resolve_confirmation(
        session_id: SessionId,
        subject_id: str,
        body: ConfirmationRequest,
        request: Request,
    ) -> JSONResponse:
        """Resolve a pending confirmation in the caller's own session only.

        Invariant 2: the only channel reachable here is the one belonging to the
        session whose token was presented — there is no path to another
        session's pending request. The approver is the session's server-side
        principal (set inside the channel); nothing in the body can override it.
        """
        state = _auth(request, session_id)
        if not state.channel.resolve(subject_id, approved=body.approved):
            # Constant detail: the response never echoes request-supplied text.
            raise HTTPException(status_code=404, detail=_NO_PENDING_CONFIRMATION)
        _log.info(
            "web.confirmation.resolved",
            session_id=session_id,
            subject_id=subject_id,
            approved=body.approved,
        )
        return JSONResponse({"status": "resolved"})

    @app.get("/sessions/{session_id}/log")
    async def session_log(session_id: SessionId, request: Request) -> JSONResponse:
        """Return the raw action-log rows for this session."""
        _auth(request, session_id)
        rows = _deps().action_log.read(session_id)
        return JSONResponse({"session_id": session_id, "rows": rows})

    return app
