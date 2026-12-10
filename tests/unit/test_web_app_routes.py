"""Tests for FastAPI web app routes (web/app.py).

Route registration is verified; full SSE delivery is exercised by
SessionEventBus + WebConfirmationChannel unit tests and the T32 manual flow.
The pending_confirmation roundtrip is tested by minting a session, starting a
request on its channel, and calling POST /sessions/{sid}/confirmations/{subject_id}.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import State
from structlog.testing import capture_logs

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.composition import ModelRuntimes
from agentic_cab.core.ports import ActionLog, ConfirmationRequest
from agentic_cab.core.types import Money
from agentic_cab.web.app import (
    _MAX_SESSIONS,
    _SESSION_COOKIE_MAX_AGE,
    _SESSION_IDLE_TTL,
    SessionRegistry,
    _create_session,
    _event_stream,
    _evict_stale_sessions,
    _SessionState,
    create_app,
)
from agentic_cab.web.sse import SessionEventBus
from tests._model_fakes import api_runtimes
from tests.unit._web_helpers import await_pending as _await_pending
from tests.unit._web_helpers import await_subscribers


def _app_state(client: TestClient) -> State:
    """The client's app state: its own session registry (`.sessions`) and SSE bus (`.bus`).

    Each `create_app()` owns both, so a test's sessions and bus never leak into another.
    """
    return client.app.state  # type: ignore[attr-defined]


# Loopback base URL for every web test client. Starlette's default Host
# (`testserver`) is not on the production allowlist and must stay off it.
_LOOPBACK_BASE_URL = "http://127.0.0.1:8000"


class _Lifespans:
    """The app lifespans one test started through `_client`; all shut down at teardown."""

    def __init__(self) -> None:
        self.stack = contextlib.ExitStack()
        self.started: set[int] = set()


_RUNNING: list[_Lifespans] = []


@pytest.fixture(autouse=True)
def _lifespans() -> Iterator[None]:
    lifespans = _Lifespans()
    _RUNNING.append(lifespans)
    try:
        with lifespans.stack:
            yield
    finally:
        _RUNNING.remove(lifespans)


def _client(fastapi_app: FastAPI, **kw: object) -> TestClient:
    """A loopback TestClient; the first one per app starts that app's lifespan.

    The lifespan builds the app's shared dependencies (store, HTTP client,
    geocoder, model client, action log), so routes need it running. Later
    clients of the same app reuse it rather than building a second set.
    """
    client = TestClient(fastapi_app, base_url=_LOOPBACK_BASE_URL, **kw)  # type: ignore[arg-type]
    lifespans = _RUNNING[-1]
    if id(fastapi_app) not in lifespans.started:
        lifespans.started.add(id(fastapi_app))
        lifespans.stack.enter_context(client)
    return client


@contextlib.asynccontextmanager
async def _async_client(
    fastapi_app: FastAPI, *, lifespan: bool = True
) -> AsyncIterator[httpx.AsyncClient]:
    """An ASGI client on the test's loop, inside the app's lifespan.

    `lifespan=False` is for a second client of an app whose lifespan another
    `_async_client` already runs.
    """
    async with contextlib.AsyncExitStack() as stack:
        if lifespan:
            await stack.enter_async_context(fastapi_app.router.lifespan_context(fastapi_app))
        yield await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=fastapi_app),
                base_url=_LOOPBACK_BASE_URL,
            )
        )


def _offline_model_client() -> MagicMock:  # wrapped by `api_runtimes` at each use
    """A model client whose every call ends the turn; no network, no API key."""
    client = MagicMock()
    client.messages.create.return_value = _end_turn_response()
    return client


def _offline_runtimes() -> ModelRuntimes:
    return api_runtimes(_offline_model_client())


def _offline_http_client() -> httpx.AsyncClient:
    """Any geocode miss fails loudly instead of reaching Nominatim."""
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(503)))


_ULID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"


def _ulid(n: int) -> str:
    """Deterministic valid session ULID, distinct per `n`."""
    return f"01KS5HMK9QJZ8PCJ92B9{n:06d}"


_BAD_SESSION_IDS = [
    "../../etc/x",
    "/abs",
    _ULID.lower(),
    "123e4567-e89b-42d3-a456-426614174000",
]


@pytest.mark.parametrize("bad", _BAD_SESSION_IDS)
def test_chat_rejects_invalid_session_id(app: TestClient, tmp_path: Path, bad: str) -> None:
    response = app.post("/chat", json={"session_id": bad, "message": "hi"})
    assert response.status_code == 422  # noqa: S101 pytest assertion
    assert not (tmp_path / "logs").exists() or list((tmp_path / "logs").iterdir()) == []  # noqa: S101 pytest assertion
    assert not _app_state(app).sessions  # noqa: S101 pytest assertion


@pytest.mark.parametrize("bad", _BAD_SESSION_IDS)
def test_events_rejects_invalid_session_id(app: TestClient, bad: str) -> None:
    assert app.get("/events", params={"session_id": bad}).status_code == 422  # noqa: S101 pytest assertion


@pytest.mark.parametrize("bad", [_ULID.lower(), "not-a-ulid", "%2E%2E"])
def test_session_log_rejects_invalid_session_id(app: TestClient, bad: str) -> None:
    assert app.get(f"/sessions/{bad}/log").status_code == 422  # noqa: S101 pytest assertion


@pytest.mark.parametrize("bad", ["..%2F..%2Fetc%2Fx", "%2Fabs"])
def test_session_log_encoded_slashes_never_reach_the_handler(app: TestClient, bad: str) -> None:
    # Decoded slashes change the route shape, so the router refuses before validation.
    assert app.get(f"/sessions/{bad}/log").status_code in (404, 422)  # noqa: S101 pytest assertion


def test_chat_accepts_minted_session(app: TestClient) -> None:
    sid = _mint(app)
    response = app.post("/chat", json={"session_id": sid, "message": "hi"})
    assert response.status_code == 200  # noqa: S101 pytest assertion
    assert response.json()["session_id"] == sid  # noqa: S101 pytest assertion


def test_session_log_accepts_minted_session(app: TestClient) -> None:
    sid = _mint(app)
    response = app.get(f"/sessions/{sid}/log")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    assert response.json() == {"session_id": sid, "rows": []}  # noqa: S101 pytest assertion


def test_post_sessions_mints_valid_ulid(app: TestClient) -> None:
    from agentic_cab.core.ids import parse_session_id

    response = app.post("/sessions")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    assert parse_session_id(response.json()["session_id"])  # noqa: S101 pytest assertion


def _session_cookie_header(response: object, sid: str) -> str:
    headers = response.headers.get_list("set-cookie")  # type: ignore[attr-defined]
    matching = [h for h in headers if h.startswith(f"cab_session_8000_{sid}=")]
    assert len(matching) == 1, headers  # noqa: S101 pytest assertion
    return matching[0]


def test_post_sessions_sets_httponly_samesite_strict_session_cookie(app: TestClient) -> None:
    response = app.post("/sessions")
    sid = response.json()["session_id"]
    header = _session_cookie_header(response, sid)
    attrs = {part.strip().lower() for part in header.split(";")[1:]}
    assert "httponly" in attrs  # noqa: S101 pytest assertion
    assert "samesite=strict" in attrs  # noqa: S101 pytest assertion
    assert "path=/" in attrs  # noqa: S101 pytest assertion
    # Bounded lifetime so cookies from reloaded tabs cannot pile up for the whole
    # browser session and overflow the Cookie header.
    assert f"max-age={int(_SESSION_COOKIE_MAX_AGE.total_seconds())}" in attrs  # noqa: S101 pytest assertion


def _make_clocked_client(tmp_path: Path) -> tuple[TestClient, FrozenClock]:
    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    client = _client(_app_with(tmp_path, clock=clock))
    return client, clock


def test_session_cookie_name_carries_the_served_port(tmp_path: Path) -> None:
    from agentic_cab.core.settings import RuntimeSettings

    settings = RuntimeSettings.from_env({"AGENTIC_CAB_WEB_PORT": "8101"})
    client = _client(_app_with(tmp_path, settings=settings))
    # Another instance's cookie on a port that is a prefix of ours: never swept.
    client.cookies.set(f"cab_session_810_{_ulid(1)}", "x")
    response = client.post("/sessions")
    sid = response.json()["session_id"]
    headers = response.headers.get_list("set-cookie")
    assert [h.split("=", 1)[0] for h in headers] == [f"cab_session_8101_{sid}"]  # noqa: S101 pytest assertion
    assert client.get(f"/sessions/{sid}/log").status_code == 200  # noqa: S101 pytest assertion


def test_post_sessions_expires_cookies_of_sessions_no_longer_live(tmp_path: Path) -> None:
    client, clock = _make_clocked_client(tmp_path)
    stale_sid = _mint(client)
    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))

    response = client.post("/sessions")  # evicts stale_sid, then sweeps its cookie
    assert stale_sid not in _app_state(client).sessions  # noqa: S101 pytest assertion
    header = _session_cookie_header(response, stale_sid)
    attrs = {part.strip().lower() for part in header.split(";")[1:]}
    assert "max-age=0" in attrs  # noqa: S101 pytest assertion
    assert "path=/" in attrs  # noqa: S101 pytest assertion
    assert client.cookies.get(f"cab_session_8000_{stale_sid}") is None  # noqa: S101 pytest assertion
    assert client.cookies.get(f"cab_session_8000_{response.json()['session_id']}")  # noqa: S101 pytest assertion


def test_post_sessions_keeps_cookies_of_live_sessions(tmp_path: Path) -> None:
    client, _clock = _make_clocked_client(tmp_path)
    live_sid = _mint(client)  # another open tab
    response = client.post("/sessions")
    headers = response.headers.get_list("set-cookie")
    assert not any(h.startswith(f"cab_session_8000_{live_sid}=") for h in headers), headers  # noqa: S101 pytest assertion
    assert client.cookies.get(f"cab_session_8000_{live_sid}")  # noqa: S101 pytest assertion


def test_post_sessions_body_carries_only_session_id(app: TestClient) -> None:
    response = app.post("/sessions")
    sid = response.json()["session_id"]
    assert list(response.json()) == ["session_id"]  # noqa: S101 pytest assertion
    token = app.cookies.get(f"cab_session_8000_{sid}")
    assert token  # noqa: S101 pytest assertion
    assert token not in response.text  # noqa: S101 pytest assertion


def test_post_sessions_mints_distinct_unguessable_tokens(app: TestClient) -> None:
    sid_a = app.post("/sessions").json()["session_id"]
    sid_b = app.post("/sessions").json()["session_id"]
    token_a = app.cookies.get(f"cab_session_8000_{sid_a}")
    token_b = app.cookies.get(f"cab_session_8000_{sid_b}")
    assert token_a  # noqa: S101 pytest assertion
    assert token_b  # noqa: S101 pytest assertion
    assert token_a != token_b  # noqa: S101 pytest assertion
    assert len(token_a) >= 43  # noqa: S101 pytest assertion
    assert len(token_b) >= 43  # noqa: S101 pytest assertion


def test_post_sessions_registers_state_with_token_and_principal(app: TestClient) -> None:
    from agentic_cab.core.ids import parse_session_id

    sid = app.post("/sessions").json()["session_id"]
    state = _app_state(app).sessions[sid]
    assert state.token == app.cookies.get(f"cab_session_8000_{sid}")  # noqa: S101 pytest assertion
    assert parse_session_id(state.principal_id)  # noqa: S101 pytest assertion
    assert state.principal_id != sid  # noqa: S101 pytest assertion
    assert state.token not in repr(state), "token must never appear in repr/logs"  # noqa: S101 pytest assertion


def _mint(client: TestClient) -> str:
    """Mint a session through the real route; the client's jar now holds its token."""
    response = client.post("/sessions")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    return response.json()["session_id"]


# Return type inferred: TestClient responses are httpx2's when it is installed.
def _call(client: TestClient, route: str, sid: str):
    if route == "chat":
        return client.post("/chat", json={"session_id": sid, "message": "hi"})
    if route == "events":
        # Only ever called on paths that must be refused before a stream opens.
        return client.get("/events", params={"session_id": sid})
    return client.get(f"/sessions/{sid}/log")


_AUTH_ROUTES = ["chat", "events", "log"]


@pytest.mark.parametrize("route", _AUTH_ROUTES)
def test_session_route_without_cookie_is_forbidden(app: TestClient, route: str) -> None:
    sid = _mint(app)
    app.cookies.clear()
    assert _call(app, route, sid).status_code == 403  # noqa: S101 pytest assertion


@pytest.mark.parametrize("route", _AUTH_ROUTES)
def test_session_route_with_wrong_cookie_is_forbidden(app: TestClient, route: str) -> None:
    import secrets

    sid = _mint(app)
    app.cookies.clear()
    app.cookies.set(f"cab_session_8000_{sid}", secrets.token_urlsafe(32))
    assert _call(app, route, sid).status_code == 403  # noqa: S101 pytest assertion


@pytest.mark.parametrize("route", _AUTH_ROUTES)
def test_session_route_for_never_minted_session_is_forbidden(app: TestClient, route: str) -> None:
    assert _call(app, route, _ulid(42)).status_code == 403  # noqa: S101 pytest assertion
    sessions = _app_state(app).sessions
    assert _ulid(42) not in sessions, "an unknown session id must never be created on demand"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("route", _AUTH_ROUTES)
def test_session_route_for_evicted_session_is_forbidden(tmp_path: Path, route: str) -> None:
    from datetime import UTC, datetime

    from agentic_cab.adapters.clock import FrozenClock

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    client = _client(_app_with(tmp_path, clock=clock))
    sid = _mint(client)
    stale_token = client.cookies.get(f"cab_session_8000_{sid}")
    assert stale_token  # noqa: S101 pytest assertion
    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    _mint(client)  # the mint runs the eviction sweep (and expires the stale cookie)
    assert sid not in _app_state(client).sessions  # noqa: S101 pytest assertion
    # Present the once-valid token anyway, as a client that ignored the expiry would.
    client.cookies.set(f"cab_session_8000_{sid}", stale_token)
    assert _call(client, route, sid).status_code == 403  # noqa: S101 pytest assertion
    assert sid not in _app_state(client).sessions, "an evicted session id is never revived"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("route", _AUTH_ROUTES)
def test_session_a_cookie_cannot_reach_session_b(tmp_path: Path, route: str) -> None:
    fastapi_app = _new_app(tmp_path)
    client_a = _client(fastapi_app)
    client_b = _client(fastapi_app)
    sid_a = _mint(client_a)
    sid_b = _mint(client_b)

    # A's jar only carries cab_session_<A>; addressing B's id finds no B cookie.
    assert _call(client_a, route, sid_b).status_code == 403  # noqa: S101 pytest assertion

    # A's token replayed under B's cookie name is still a mismatch.
    token_a = client_a.cookies.get(f"cab_session_8000_{sid_a}")
    assert token_a  # noqa: S101 pytest assertion
    client_a.cookies.set(f"cab_session_8000_{sid_b}", token_a)
    assert _call(client_a, route, sid_b).status_code == 403  # noqa: S101 pytest assertion


def test_app_js_uses_server_minted_session_id() -> None:
    js = (Path(__file__).resolve().parents[2] / "src/agentic_cab/web/static/app.js").read_text(
        encoding="utf-8"
    )
    assert "randomUUID" not in js  # noqa: S101 pytest assertion
    assert '"/sessions"' in js  # noqa: S101 pytest assertion


def test_app_js_posts_confirmations_to_session_route_without_approver() -> None:
    import re

    js = (Path(__file__).resolve().parents[2] / "src/agentic_cab/web/static/app.js").read_text(
        encoding="utf-8"
    )
    assert "approver" not in js, "the browser must never send an approver"  # noqa: S101 pytest assertion
    assert '"/confirmations/"' in js  # noqa: S101 pytest assertion
    # Every "/confirmations/" path is built under the "/sessions/" prefix.
    for match in re.finditer(r'"/confirmations/"', js):
        preceding = js[max(0, match.start() - 120) : match.start()]
        assert '"/sessions/"' in preceding, preceding  # noqa: S101 pytest assertion
    assert 'credentials: "same-origin"' in js  # noqa: S101 pytest assertion


@pytest.fixture
def app(tmp_path: Path) -> TestClient:
    """Create a TestClient with isolated filesystem dirs."""
    return _client(_new_app(tmp_path), raise_server_exceptions=True)


async def test_test_client_targets_loopback_host(tmp_path: Path) -> None:
    """Every web test client talks to a loopback host, the production default allowlist."""
    assert _client(_new_app(tmp_path)).base_url.host == "127.0.0.1"  # noqa: S101 pytest assertion
    async with _async_client(_new_app(tmp_path / "async")) as client:
        assert client.base_url.host == "127.0.0.1"  # noqa: S101 pytest assertion


# ---------- Host allowlist (DNS-rebinding defence) ----------

_HOST_CHECKED_REQUESTS: list[tuple[str, str, dict[str, object] | None]] = [
    ("GET", "/", None),
    ("POST", "/sessions", None),
    ("POST", "/chat", {"session_id": _ULID, "message": "hi"}),
    ("POST", f"/sessions/{_ULID}/confirmations/draft-x", {"approved": True}),
]


@pytest.mark.parametrize("host", ["evil.example", "testserver", "evil.example:8000"])
@pytest.mark.parametrize(("method", "path", "body"), _HOST_CHECKED_REQUESTS)
def test_foreign_host_is_rejected_with_400(
    app: TestClient, host: str, method: str, path: str, body: dict[str, object] | None
) -> None:
    response = app.request(method, path, json=body, headers={"host": host})
    assert response.status_code == 400  # noqa: S101 pytest assertion
    assert not _app_state(app).sessions, "a foreign-Host request must never reach a route"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "localhost:8000", "127.0.0.1:8000"])
def test_loopback_hosts_are_accepted(app: TestClient, host: str) -> None:
    assert app.get("/", headers={"host": host}).status_code == 200  # noqa: S101 pytest assertion
    assert app.post("/sessions", headers={"host": host}).status_code == 200  # noqa: S101 pytest assertion


def _app_with(tmp_path: Path, **kw: object) -> FastAPI:
    """An app over `tmp_path` dirs with an offline model and HTTP client unless `kw` says else."""
    kw.setdefault("model_runtimes_factory", lambda: api_runtimes(_offline_model_client()))
    kw.setdefault("http_client_factory", _offline_http_client)
    return create_app(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=tmp_path / "fixtures",
        **kw,  # type: ignore[arg-type]
    )


def _host_status(fastapi_app: FastAPI, host: str) -> int:
    return _client(fastapi_app).get("/", headers={"host": host}).status_code


def test_bind_host_argument_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTIC_CAB_WEB_HOST", raising=False)
    fastapi_app = _app_with(tmp_path, bind_host="192.168.1.5")
    assert _host_status(fastapi_app, "192.168.1.5") == 200  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "192.168.1.5:8000") == 200  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "127.0.0.1") == 200  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "evil.example") == 400  # noqa: S101 pytest assertion


def test_bind_host_env_var_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTIC_CAB_WEB_HOST", "192.168.1.5")
    fastapi_app = _app_with(tmp_path)
    assert _host_status(fastapi_app, "192.168.1.5") == 200  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "evil.example") == 400  # noqa: S101 pytest assertion


def test_bind_host_argument_wins_over_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTIC_CAB_WEB_HOST", "10.0.0.9")
    fastapi_app = _app_with(tmp_path, bind_host="192.168.1.5")
    assert _host_status(fastapi_app, "192.168.1.5") == 200  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "10.0.0.9") == 400  # noqa: S101 pytest assertion


def _app_bound_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, source: str
) -> FastAPI:
    """Build the app with `host` configured via the `bind_host` argument or the env var."""
    if source == "env":
        monkeypatch.setenv("AGENTIC_CAB_WEB_HOST", host)
        return _app_with(tmp_path)
    monkeypatch.delenv("AGENTIC_CAB_WEB_HOST", raising=False)
    return _app_with(tmp_path, bind_host=host)


@pytest.mark.parametrize("wildcard", ["0.0.0.0", "::", ""])  # noqa: S104 wildcard is the input under test
@pytest.mark.parametrize("source", ["arg", "env"])
def test_wildcard_bind_host_adds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wildcard: str, source: str
) -> None:
    fastapi_app = _app_bound_to(tmp_path, monkeypatch, wildcard, source)
    assert _host_status(fastapi_app, "evil.example") == 400  # noqa: S101 pytest assertion
    assert _host_status(fastapi_app, "127.0.0.1") == 200  # noqa: S101 pytest assertion


@pytest.mark.parametrize("star", ["*", "*.example"])
@pytest.mark.parametrize("source", ["arg", "env"])
def test_star_bind_host_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, star: str, source: str
) -> None:
    with pytest.raises(ValueError, match="bind host"):
        _app_bound_to(tmp_path, monkeypatch, star, source)


def test_architecture_doc_names_host_and_origin_checks() -> None:
    doc = (Path(__file__).resolve().parents[2] / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "TrustedHostMiddleware" in doc  # noqa: S101 pytest assertion
    assert "AGENTIC_CAB_WEB_HOST" in doc  # noqa: S101 pytest assertion
    assert "SameOriginMiddleware" in doc  # noqa: S101 pytest assertion
    assert "Origin" in doc  # noqa: S101 pytest assertion


def test_architecture_doc_describes_sse_fanout_and_error_contract() -> None:
    doc = (Path(__file__).resolve().parents[2] / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "per-subscriber" in doc  # noqa: S101 pytest assertion
    assert "correlation_id" in doc  # noqa: S101 pytest assertion
    assert "close_session" in doc  # noqa: S101 pytest assertion


def test_get_index_serves_html(app: TestClient) -> None:
    """GET / returns 200 with HTML content (or 404 if static not built yet)."""
    response = app.get("/")
    # In the test environment the static dir exists with index.html.
    # If not present, a 404 is acceptable at this stage.
    assert response.status_code in (200, 404)  # noqa: S101 pytest assertion
    if response.status_code == 200:
        assert "text/html" in response.headers["content-type"]  # noqa: S101 pytest assertion


# ---------- Session-scoped confirmations ----------
#
# These drive the app through httpx.AsyncClient + ASGITransport so the route and
# the awaiting WebConfirmationChannel future share one event loop (no thread hop).


async def _amint(client: httpx.AsyncClient) -> str:
    response = await client.post("/sessions")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    return response.json()["session_id"]


def _confirmation_req(subject_id: str) -> ConfirmationRequest:
    from datetime import UTC, datetime

    return ConfirmationRequest(
        subject_id=subject_id,
        subject_kind="draft",
        summary="Book UberX from A to B",
        fingerprint="a" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )


def _new_app(tmp_path: Path) -> FastAPI:
    return _app_with(tmp_path)


async def test_session_scoped_confirmation_resolves_pending_future(tmp_path: Path) -> None:
    """POST /sessions/{sid}/confirmations/{subject_id} resolves that session's future."""
    fastapi_app = _new_app(tmp_path)
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        channel = fastapi_app.state.sessions[sid].channel
        task = asyncio.ensure_future(channel.request(_confirmation_req("draft-xyz")))
        await _await_pending(channel)

        response = await client.post(
            f"/sessions/{sid}/confirmations/draft-xyz", json={"approved": True}
        )
        assert response.status_code == 200  # noqa: S101 pytest assertion
        assert response.json()["status"] == "resolved"  # noqa: S101 pytest assertion

        result = await asyncio.wait_for(task, timeout=3.0)
        assert result.approved is True  # noqa: S101 pytest assertion
        assert result.reason == "approved"  # noqa: S101 pytest assertion


async def test_session_scoped_confirmation_returns_404_when_no_pending(tmp_path: Path) -> None:
    async with _async_client(_new_app(tmp_path)) as client:
        sid = await _amint(client)
        response = await client.post(
            f"/sessions/{sid}/confirmations/nonexistent-id", json={"approved": True}
        )
        assert response.status_code == 404  # noqa: S101 pytest assertion


async def test_session_scoped_confirmation_requires_session_token(tmp_path: Path) -> None:
    fastapi_app = _new_app(tmp_path)
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        channel = fastapi_app.state.sessions[sid].channel
        task = asyncio.ensure_future(channel.request(_confirmation_req("draft-tok")))
        await _await_pending(channel)

        client.cookies.clear()
        response = await client.post(
            f"/sessions/{sid}/confirmations/draft-tok", json={"approved": True}
        )
        assert response.status_code == 403  # noqa: S101 pytest assertion
        assert channel.has_pending(), "an unauthenticated POST must not touch the gate"  # noqa: S101 pytest assertion

        channel.resolve("draft-tok", approved=False)
        await asyncio.wait_for(task, timeout=3.0)


async def test_cross_session_approval_is_rejected(tmp_path: Path) -> None:
    """Session A can neither address B's route nor reach B's pending request via its own."""
    fastapi_app = _new_app(tmp_path)
    async with (
        _async_client(fastapi_app) as client_a,
        _async_client(fastapi_app, lifespan=False) as client_b,
    ):
        sid_a = await _amint(client_a)
        sid_b = await _amint(client_b)
        channel_b = fastapi_app.state.sessions[sid_b].channel
        task = asyncio.ensure_future(channel_b.request(_confirmation_req("draft-of-b")))
        await _await_pending(channel_b)

        # A addresses B's session: no B token in A's jar → 403.
        response = await client_a.post(
            f"/sessions/{sid_b}/confirmations/draft-of-b", json={"approved": True}
        )
        assert response.status_code == 403  # noqa: S101 pytest assertion

        # A addresses its own session with B's subject id → not pending there → 404.
        response = await client_a.post(
            f"/sessions/{sid_a}/confirmations/draft-of-b", json={"approved": True}
        )
        assert response.status_code == 404  # noqa: S101 pytest assertion

        assert channel_b.has_pending(), "B's pending confirmation must be untouched"  # noqa: S101 pytest assertion
        assert not task.done()  # noqa: S101 pytest assertion

        # B resolves its own request normally.
        response = await client_b.post(
            f"/sessions/{sid_b}/confirmations/draft-of-b", json={"approved": True}
        )
        assert response.status_code == 200  # noqa: S101 pytest assertion
        result = await asyncio.wait_for(task, timeout=3.0)
        assert result.approved is True  # noqa: S101 pytest assertion
        assert result.approver_id == fastapi_app.state.sessions[sid_b].principal_id  # noqa: S101 pytest assertion


async def test_body_supplied_approver_is_ignored(tmp_path: Path) -> None:
    fastapi_app = _new_app(tmp_path)
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        channel = fastapi_app.state.sessions[sid].channel
        task = asyncio.ensure_future(channel.request(_confirmation_req("draft-mallory")))
        await _await_pending(channel)

        response = await client.post(
            f"/sessions/{sid}/confirmations/draft-mallory",
            json={"approved": True, "approver": "mallory", "approver_id": "mallory"},
        )
        assert response.status_code == 200  # noqa: S101 pytest assertion

        result = await asyncio.wait_for(task, timeout=3.0)
        assert result.approver == "web-user"  # noqa: S101 pytest assertion
        assert result.approver_id == fastapi_app.state.sessions[sid].principal_id  # noqa: S101 pytest assertion
        assert result.channel == "web"  # noqa: S101 pytest assertion
        assert "mallory" not in result.model_dump_json()  # noqa: S101 pytest assertion


def test_old_unscoped_confirmation_route_is_gone(app: TestClient) -> None:
    route_paths = [getattr(r, "path", None) for r in app.app.routes]  # type: ignore[attr-defined]
    assert "/confirmations/{subject_id}" not in route_paths  # noqa: S101 pytest assertion
    assert "/sessions/{session_id}/confirmations/{subject_id}" in route_paths  # noqa: S101 pytest assertion
    response = app.post("/confirmations/anything", json={"approved": True})
    assert response.status_code in (404, 405)  # noqa: S101 pytest assertion


async def test_full_confirm_flow_logs_principal_and_never_the_token(
    tmp_path: Path, meter: object
) -> None:
    """End to end: confirm_booking awaits the session's web gate, the browser approves
    over the session route with a forged approver, and the action log records the
    server-side principal — and nowhere contains the session token (invariant 15)."""
    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.clock import SystemClock
    from agentic_cab.adapters.state_store import SqliteStateStore
    from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
    from agentic_cab.tools.discover import discover_options
    from agentic_cab.tools.geocode_ledger import GeocodeLedger
    from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
    from tests._fakes import ALLOW_ALL, seed_stops

    fastapi_app = _new_app(tmp_path)
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        token = client.cookies.get(f"cab_session_8000_{sid}")
        assert token  # noqa: S101 pytest assertion
        state = fastapi_app.state.sessions[sid]
        store = SqliteStateStore(db_path=tmp_path / "data" / "state.db", check_same_thread=False)
        log = JSONLActionLog(log_dir=tmp_path / "logs")
        clock = SystemClock()

        geocodes = GeocodeLedger()
        discovered = await discover_options(
            seed_stops(geocodes),
            provider=state.sim,
            ledger=geocodes,
            log=log,
            clock=clock,
            session_id=sid,
            turn_id="T",
        )
        prepared = await prepare_booking(
            PrepareArgs(option_id=discovered["options"][0]["option_id"]),
            provider=state.sim,
            store=store,
            log=log,
            clock=clock,
            session_id=sid,
            turn_id="T",
        )
        draft_id = prepared["draft_id"]

        task = asyncio.ensure_future(
            confirm_booking(
                ConfirmArgs(draft_id=draft_id),
                provider=state.sim,
                store=store,
                log=log,
                policy=ALLOW_ALL,
                channel=state.channel,
                clock=clock,
                meter=meter,  # type: ignore[arg-type]
                session_id=sid,
                turn_id="T",
            )
        )
        await _await_pending(state.channel)
        response = await client.post(
            f"/sessions/{sid}/confirmations/{draft_id}",
            json={"approved": True, "approver": "mallory"},
        )
        assert response.status_code == 200  # noqa: S101 pytest assertion
        result = await asyncio.wait_for(task, timeout=5.0)
        assert result["status"] == "confirmed"  # noqa: S101 pytest assertion

        rows = [r for r in log.read(sid) if r["action_id"] == result["action_id"]]
        assert [r["kind"] for r in rows] == ["requested", "verified", "executed", "outcome"]  # noqa: S101 pytest assertion
        confirmation = next(r for r in rows if r["kind"] == "verified")["checks"]["confirmation"]
        assert confirmation["approver"] == "web-user"  # noqa: S101 pytest assertion
        assert confirmation["approver_id"] == state.principal_id  # noqa: S101 pytest assertion
        assert confirmation["channel"] == "web"  # noqa: S101 pytest assertion

        log_files = list((tmp_path / "logs").rglob("*"))
        assert log_files  # noqa: S101 pytest assertion
        for path in log_files:
            if path.is_file():
                assert token not in path.read_text(encoding="utf-8"), path  # noqa: S101 pytest assertion


def test_get_events_route_is_registered(tmp_path: Path) -> None:
    """GET /events route is registered and responds with text/event-stream.

    SSE streaming limitation with starlette TestClient / httpx ASGITransport:
    Both TestClient (sync WSGI shim) and httpx.AsyncClient ASGI transport call
    ``await app(scope, receive, send)`` and wait for the full response before
    returning. For an infinite SSE stream this creates a deadlock — the app
    cannot finish until the client reads, but the client cannot read until the
    await returns.

    The workaround is to verify the route without consuming the body. We do this
    by checking the /events route is registered in the app's URL routes. The
    actual SSE delivery is validated end-to-end in T32 (``make web`` manual flow)
    and is independently exercised by the SessionEventBus and
    WebConfirmationChannel unit tests.
    """
    fastapi_app = _new_app(tmp_path)
    # Verify the /events route is registered in the app.
    route_paths = [getattr(r, "path", None) for r in fastapi_app.routes]
    assert "/events" in route_paths, f"Expected /events route; found: {route_paths}"  # noqa: S101 pytest assertion


def test_get_session_log_returns_empty_for_fresh_session(tmp_path: Path) -> None:
    """GET /sessions/{id}/log returns an empty rows list for a freshly minted session."""
    client = _client(_new_app(tmp_path), raise_server_exceptions=True)

    sid = _mint(client)
    response = client.get(f"/sessions/{sid}/log")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    data = response.json()
    assert data["session_id"] == sid  # noqa: S101 pytest assertion
    assert data["rows"] == []  # noqa: S101 pytest assertion


def test_startup_flushes_pending_confirmations(tmp_path: Path) -> None:
    """On startup, pending_confirmations rows are re-published to the SSE bus.

    We seed the pending_confirmations table directly (bypassing the channel)
    to simulate a prior process crash. Then we start the app and verify that
    the startup hook publishes each non-expired row to the bus.

    Because the bus publish is fire-and-forget (no in-memory future to await),
    we verify the startup hook ran without error and the SQLite table is
    readable by the startup store path.
    """
    from datetime import UTC, datetime, timedelta

    from agentic_cab.adapters.state_store import SqliteStateStore
    from agentic_cab.core.ports import ConfirmationRequest

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Pre-seed the DB with a pending confirmation.
    store = SqliteStateStore(db_path=data_dir / "state.db")
    store.apply_schema()
    req = ConfirmationRequest(
        subject_id="draft-startup-test",
        subject_kind="draft",
        summary="Book UberX $15.00?",
        fingerprint="c" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=datetime.now(UTC) + timedelta(seconds=3600),
    )
    store.put_pending_confirmation(
        subject_id=req.subject_id,
        session_id="sess-startup",
        request_json=req.model_dump_json(),
        expires_at=req.expires_at,
    )

    # Creating the app triggers the startup hook when used as a context manager.
    fastapi_app = _new_app(tmp_path)
    # Entering the TestClient context runs lifespan startup.
    with TestClient(fastapi_app, base_url=_LOOPBACK_BASE_URL, raise_server_exceptions=True):
        pass

    # The pending row is still in the DB (startup hook publishes but does NOT pop).
    pending = store.list_pending_confirmations(now=datetime.now(UTC))
    ids = {r.request.subject_id for r in pending}
    assert "draft-startup-test" in ids  # noqa: S101 pytest assertion
    # Nobody is subscribed at startup: the flush publishes into an empty bus and
    # must not create an entry for the pre-restart session.
    assert fastapi_app.state.bus.session_count() == 0  # noqa: S101 pytest assertion


def test_startup_hook_purges_undecodable_pending_confirmations(tmp_path: Path) -> None:
    """A pending row in an old request shape is dropped by the startup flush."""
    import json
    from datetime import UTC, datetime, timedelta

    from agentic_cab.adapters.state_store import SqliteStateStore

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SqliteStateStore(db_path=data_dir / "state.db")
    store.apply_schema()
    expires_at = datetime.now(UTC) + timedelta(seconds=3600)
    store.put_pending_confirmation(
        subject_id="draft-old-shape",
        session_id="sess-old-shape",
        request_json=json.dumps({"subject_id": "draft-old-shape", "details": {}}),
        expires_at=expires_at,
    )

    fastapi_app = _new_app(tmp_path)
    with TestClient(fastapi_app, base_url=_LOOPBACK_BASE_URL, raise_server_exceptions=True):
        pass

    assert store.purge_undecodable_pending_confirmations() == 0  # noqa: S101 pytest assertion


def test_startup_hook_publishes_to_session_id_not_subject_id(tmp_path: Path) -> None:
    """Startup hook must call bus.publish(session_id, ...) — not publish(subject_id, ...).

    We verify this by setting the app's bus (`app.state.bus`) to a recording stub,
    pre-seeding a pending_confirmations row, then forcing the lifespan startup
    to run via TestClient context manager.  The captured publish key must equal
    the session_id stored in the DB row, NOT the subject_id of the request.
    """
    from datetime import UTC, datetime, timedelta

    from agentic_cab.adapters.state_store import SqliteStateStore
    from agentic_cab.core.ports import ConfirmationRequest

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    session_id = "sess-bus-key-test"
    subject_id = "draft-bus-key-subject"

    store = SqliteStateStore(db_path=data_dir / "state.db")
    store.apply_schema()
    req = ConfirmationRequest(
        subject_id=subject_id,
        subject_kind="draft",
        summary="Book UberX $20.00?",
        fingerprint="d" * 64,
        displayed_price=Money(amount_cents=2000, currency="USD"),
        expires_at=datetime.now(UTC) + timedelta(seconds=3600),
    )
    store.put_pending_confirmation(
        subject_id=req.subject_id,
        session_id=session_id,
        request_json=req.model_dump_json(),
        expires_at=req.expires_at,
    )

    # Install a recording stub as this app's bus.
    publish_calls: list[tuple[str, dict]] = []

    class _RecordingBus:
        def publish(self, key: str, payload: dict) -> None:
            publish_calls.append((key, payload))

        async def subscribe(self, key: str):  # type: ignore[return]
            return
            yield  # make it a generator

    fastapi_app = _new_app(tmp_path)
    fastapi_app.state.bus = _RecordingBus()
    with TestClient(fastapi_app, base_url=_LOOPBACK_BASE_URL, raise_server_exceptions=True):
        # Lifespan startup runs on __enter__.
        pass

    assert publish_calls, "Expected at least one publish call from the startup hook"  # noqa: S101 pytest assertion
    keys_used = [call[0] for call in publish_calls]
    # session_id must be used as the bus key, not subject_id
    assert session_id in keys_used  # noqa: S101 pytest assertion
    assert subject_id not in keys_used  # noqa: S101 pytest assertion


def test_get_sim_memoizes_per_session(app: TestClient) -> None:
    """Two turns on the same session use the same UberSimAdapter.

    Regression: a fresh adapter per turn loses `_option_cache`, so the second
    turn's `prepare_booking(option_id=…)` raises `unknown option_id` for an
    option discovered in the first turn.
    """
    sid_a = _mint(app)
    sid_b = _mint(app)
    sessions = _app_state(app).sessions

    sim_a1 = sessions[sid_a].sim
    assert app.post("/chat", json={"session_id": sid_a, "message": "hi"}).status_code == 200  # noqa: S101 pytest assertion
    sim_a2 = sessions[sid_a].sim
    sim_b = sessions[sid_b].sim

    assert sim_a1 is sim_a2, "same session must reuse the cached adapter"  # noqa: S101 pytest assertion
    assert sim_a1 is not sim_b, "different sessions must get distinct adapters"  # noqa: S101 pytest assertion


def _gated_tool_use_response(tool_name: str, tool_input: dict) -> MagicMock:
    """A stubbed model response asking for one gated tool. No network call is made."""
    usage = MagicMock()
    usage.input_tokens = 100
    usage.output_tokens = 20
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0

    block = MagicMock()
    block.type = "tool_use"
    block.name = tool_name
    block.id = f"tu_{tool_name}"
    block.input = tool_input

    response = MagicMock()
    response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = usage
    return response


def _end_turn_response() -> MagicMock:
    usage = MagicMock()
    usage.input_tokens = 100
    usage.output_tokens = 20
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0

    block = MagicMock()
    block.type = "text"
    block.text = "All done."

    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [block]
    response.usage = usage
    return response


def test_post_chat_uses_one_meter_for_run_turn_and_both_gated_tools(tmp_path: Path) -> None:
    """POST /chat must pass the session's single CostMeter to run_turn AND to the
    gated tools the handlers dispatch to.

    Regression: a second meter anywhere on this route means confirm_booking /
    cancel_booking drain a buffer run_turn never filled — every web cost row then
    reports `[]` / 0, silently and forever.

    The assertion lands on `confirm_booking` / `cancel_booking` themselves rather than
    on `build_handlers`, because build_handlers receiving the right meter says nothing
    about what the closures it builds pass onward. The ids are bogus, so both tools
    reject before the gate and the background turn finishes without a human.
    """
    captured: dict[str, object] = {}

    import agentic_cab.tools.catalog as catalog_mod
    import agentic_cab.web.app as app_mod

    real_run_turn = app_mod.run_turn
    real_confirm_booking = catalog_mod.confirm_booking
    real_cancel_booking = catalog_mod.cancel_booking

    async def _spy_run_turn(client: object, **kwargs: object) -> object:
        captured["run_turn_meter"] = kwargs["meter"]
        return await real_run_turn(client, **kwargs)  # type: ignore[arg-type]

    async def _spy_confirm_booking(*args: object, **kwargs: object) -> object:
        captured["confirm_booking_meter"] = kwargs["meter"]
        return await real_confirm_booking(*args, **kwargs)  # type: ignore[arg-type]

    async def _spy_cancel_booking(*args: object, **kwargs: object) -> object:
        captured["cancel_booking_meter"] = kwargs["meter"]
        return await real_cancel_booking(*args, **kwargs)  # type: ignore[arg-type]

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = [
        _gated_tool_use_response("confirm_booking", {"draft_id": "no-such-draft"}),
        _gated_tool_use_response("cancel_booking", {"booking_id": "no-such-booking"}),
        _end_turn_response(),
    ]

    fastapi_app = _app_with(tmp_path, model_runtimes_factory=lambda: api_runtimes(stub_client))

    with (
        patch("agentic_cab.web.app.run_turn", side_effect=_spy_run_turn),
        patch("agentic_cab.tools.catalog.confirm_booking", side_effect=_spy_confirm_booking),
        patch("agentic_cab.tools.catalog.cancel_booking", side_effect=_spy_cancel_booking),
        TestClient(
            fastapi_app, base_url=_LOOPBACK_BASE_URL, raise_server_exceptions=True
        ) as client,
    ):
        sid = _mint(client)
        response = client.post(
            "/chat",
            json={"session_id": sid, "message": "confirm then cancel"},
        )
        assert response.status_code == 200  # noqa: S101 pytest assertion

        # The turn runs in a background task on the TestClient's portal loop; poll
        # (bounded) until both gated tools have been reached.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and "cancel_booking_meter" not in captured:
            time.sleep(0.01)

    assert "run_turn_meter" in captured, "run_turn was not called"  # noqa: S101 pytest assertion
    assert "confirm_booking_meter" in captured, "the confirm_booking handler was not reached"  # noqa: S101 pytest assertion
    assert "cancel_booking_meter" in captured, "the cancel_booking handler was not reached"  # noqa: S101 pytest assertion

    session_meter = fastapi_app.state.sessions[sid].meter
    assert captured["run_turn_meter"] is session_meter  # noqa: S101 pytest assertion
    assert captured["confirm_booking_meter"] is session_meter, (  # noqa: S101 pytest assertion
        "confirm_booking must receive the session's own CostMeter"
    )
    assert captured["cancel_booking_meter"] is session_meter, (  # noqa: S101 pytest assertion
        "cancel_booking must receive the session's own CostMeter"
    )


def _tool_use(step: int, tool_name: str, tool_input: dict) -> MagicMock:
    response = _gated_tool_use_response(tool_name, tool_input)
    response.content[0].id = f"tu_{step:03d}"
    return response


def _geocode_ids(messages: list[dict]) -> list[str]:
    """geocode_ids from every geocode_address tool_result in the conversation."""
    ids: list[str] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                payload = json.loads(block["content"])
                if "geocode_id" in payload:
                    ids.append(payload["geocode_id"])
    return ids


def _wait_until(predicate: object, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():  # type: ignore[operator]
        time.sleep(0.01)


def test_geocode_id_from_one_web_turn_resolves_in_the_next(tmp_path: Path) -> None:
    """POST /chat rebuilds the handlers every turn; the geocode ledger must not reset.

    Turn 1 geocodes both stops; turn 2 passes the minted ids to discover_options. Both
    builds must share the ledger on the session's state, or turn 2 gets
    UnknownGeocodeId for ids this very session was handed.
    """
    from agentic_cab.adapters.geocoding.cache import GeocodeCache
    from agentic_cab.core.types import AddressRef

    fixtures = tmp_path / "fixtures"
    cache = GeocodeCache(cache_dir=fixtures)
    for query, (lat, lng) in {"A": (37.7749, -122.4194), "B": (37.7849, -122.4094)}.items():
        cache.put(
            query,
            AddressRef(
                raw=query,
                formatted=f"Stop {query}, Testville",
                lat=lat,
                lng=lng,
                confidence=0.95,
                provider_metadata={"alternates": []},
            ),
        )

    step = 0

    def _create(**kwargs: object) -> MagicMock:
        nonlocal step
        current = step
        step += 1
        if current == 0:
            return _tool_use(current, "geocode_address", {"query": "A"})
        if current == 1:
            return _tool_use(current, "geocode_address", {"query": "B"})
        if current == 3:  # turn 2's first model call
            pickup, dropoff = _geocode_ids(kwargs["messages"])  # type: ignore[arg-type]
            return _tool_use(
                current,
                "discover_options",
                {"pickup_geocode_id": pickup, "dropoff_geocode_id": dropoff},
            )
        return _end_turn_response()

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = _create

    import agentic_cab.tools.catalog as catalog_mod

    real_discover = catalog_mod.discover_options
    discovered: list[dict] = []

    async def _spy_discover(*args: object, **kwargs: object) -> dict:
        result = await real_discover(*args, **kwargs)  # type: ignore[arg-type]
        discovered.append(result)
        return result

    fastapi_app = _app_with(tmp_path, model_runtimes_factory=lambda: api_runtimes(stub_client))
    with (
        patch("agentic_cab.tools.catalog.discover_options", side_effect=_spy_discover),
        TestClient(
            fastapi_app, base_url=_LOOPBACK_BASE_URL, raise_server_exceptions=True
        ) as client,
    ):
        sid = _mint(client)
        turn_1 = client.post("/chat", json={"session_id": sid, "message": "A to B"})
        assert turn_1.status_code == 200  # noqa: S101 pytest assertion
        _wait_until(lambda: bool(fastapi_app.state.sessions[sid].history))
        turn_2 = client.post("/chat", json={"session_id": sid, "message": "options?"})
        assert turn_2.status_code == 200  # noqa: S101 pytest assertion
        _wait_until(lambda: bool(discovered))

    assert len(discovered) == 1, "discover_options was not reached in turn 2"  # noqa: S101 pytest assertion
    assert "options" in discovered[0], discovered[0]  # noqa: S101 pytest assertion
    route = discovered[0]["options"][0]["details"]["route"]
    assert route["pickup"]["formatted"] == "Stop A, Testville"  # noqa: S101 pytest assertion
    assert route["dropoff"]["formatted"] == "Stop B, Testville"  # noqa: S101 pytest assertion


def test_get_meter_is_stable_per_session_and_distinct_across_sessions(app: TestClient) -> None:
    """Two turns on one session see the same CostMeter; two sessions never share one.

    The route-level test above pins the wiring; this pins the registry itself — a
    shared meter across sessions would cross-attribute one user's spend to another.
    """
    sid_a = _mint(app)
    sid_b = _mint(app)
    sessions = _app_state(app).sessions

    meter_a1 = sessions[sid_a].meter
    assert app.post("/chat", json={"session_id": sid_a, "message": "hi"}).status_code == 200  # noqa: S101 pytest assertion
    meter_a2 = sessions[sid_a].meter
    meter_b = sessions[sid_b].meter

    assert meter_a1 is meter_a2, "same session must reuse the cached meter"  # noqa: S101 pytest assertion
    assert meter_a1 is not meter_b, "different sessions must get distinct meters"  # noqa: S101 pytest assertion


def test_post_chat_kicks_off_a_turn(tmp_path: Path) -> None:
    """POST /chat returns 200 immediately (agent runs in background task).

    The agent loop integration is tested end-to-end in T32. Here we only verify
    the endpoint is wired and returns the session_id echo.
    """
    client = _client(_new_app(tmp_path), raise_server_exceptions=False)

    sid = _mint(client)
    response = client.post(
        "/chat",
        json={"session_id": sid, "message": "hello"},
    )
    # 200 means the background task was kicked off; any agent error would be
    # emitted as an SSE error event, not as an HTTP error.
    assert response.status_code == 200  # noqa: S101 pytest assertion
    data = response.json()
    assert data["status"] == "ok"  # noqa: S101 pytest assertion
    assert data["session_id"] == sid  # noqa: S101 pytest assertion


# ---------- Per-app dependencies: built once in the lifespan, closed on shutdown ----------


async def _until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


async def test_turns_of_every_session_share_one_store_geocoder_and_runtime_source(
    tmp_path: Path,
) -> None:
    """Two sessions, one turn each: one store, one geocoder and one model runtime
    source for all, and one runtime per session (its own, held on its state)."""
    import agentic_cab.web.app as app_mod
    from agentic_cab.adapters.state_store import SqliteStateStore

    runtimes = api_runtimes(_offline_model_client())
    model_runtimes_factory = MagicMock(return_value=runtimes)
    turn_clients: list[object] = []
    handler_deps: list[tuple[object, object]] = []
    real_build_handlers = app_mod.build_handlers

    async def _spy_run_turn(client: object, **_kwargs: object) -> tuple[str, list[object]]:
        turn_clients.append(client)
        return "ok", []

    def _spy_build_handlers(**kwargs: object) -> object:
        handler_deps.append((kwargs["store"], kwargs["geocoder"]))
        return real_build_handlers(**kwargs)  # type: ignore[arg-type]

    real_init = SqliteStateStore.__init__
    fastapi_app = _app_with(tmp_path, model_runtimes_factory=model_runtimes_factory)
    with (
        patch.object(SqliteStateStore, "__init__", autospec=True, side_effect=real_init) as init,
        patch("agentic_cab.web.app.run_turn", side_effect=_spy_run_turn),
        patch("agentic_cab.web.app.build_handlers", side_effect=_spy_build_handlers),
    ):
        async with _async_client(fastapi_app) as client:
            for _ in range(2):
                sid = await _amint(client)
                response = await client.post("/chat", json={"session_id": sid, "message": "hi"})
                assert response.status_code == 200  # noqa: S101 pytest assertion
            await _until(lambda: len(turn_clients) == 2)
            deps = fastapi_app.state.deps
            session_runtimes = [s.model_runtime for s in fastapi_app.state.sessions.values()]

        assert init.call_count == 1, "one SqliteStateStore per app lifespan"  # noqa: S101 pytest assertion

    model_runtimes_factory.assert_called_once_with()
    assert deps.model_runtimes is runtimes  # noqa: S101 pytest assertion
    assert turn_clients == session_runtimes  # noqa: S101 pytest assertion
    assert turn_clients[0] is not turn_clients[1], "each session has its own runtime"  # noqa: S101 pytest assertion
    assert handler_deps == [(deps.store, deps.geocoder)] * 2  # noqa: S101 pytest assertion


async def test_shutdown_closes_the_http_client_store_and_model_client(tmp_path: Path) -> None:
    import sqlite3

    model_client = _offline_model_client()
    http = _offline_http_client()
    fastapi_app = _app_with(
        tmp_path,
        model_runtimes_factory=lambda: api_runtimes(model_client),
        http_client_factory=lambda: http,
    )
    async with _async_client(fastapi_app) as client:
        await _amint(client)
        deps = fastapi_app.state.deps
        assert deps.http is http  # noqa: S101 pytest assertion
        assert not http.is_closed  # noqa: S101 pytest assertion

    assert http.is_closed  # noqa: S101 pytest assertion
    with pytest.raises(sqlite3.ProgrammingError):
        deps.store.list_active_bookings()
    model_client.close.assert_called_once_with()


def _geocode_then_end(**kwargs: object) -> MagicMock:
    """Scripted model: geocode "A" (a read-only tool), then end the turn."""
    last = kwargs["messages"][-1]  # type: ignore[index]
    if isinstance(last["content"], list) and last["content"][0].get("type") == "tool_result":
        return _end_turn_response()
    return _tool_use(0, "geocode_address", {"query": "A"})


async def test_one_action_log_per_app_still_writes_one_file_per_session(tmp_path: Path) -> None:
    """Both sessions' turns go through the app's single log; rows never cross files."""
    import agentic_cab.web.app as app_mod
    from tests.unit._cost_helpers import seed_geocode_fixtures

    seed_geocode_fixtures(tmp_path / "fixtures")
    model_client = MagicMock()
    model_client.messages.create.side_effect = _geocode_then_end
    turn_logs: list[ActionLog] = []
    real_build_handlers = app_mod.build_handlers

    def _spy_build_handlers(**kwargs: object) -> object:
        turn_logs.append(kwargs["log"])  # type: ignore[arg-type]
        return real_build_handlers(**kwargs)  # type: ignore[arg-type]

    fastapi_app = _app_with(tmp_path, model_runtimes_factory=lambda: api_runtimes(model_client))
    with patch("agentic_cab.web.app.build_handlers", side_effect=_spy_build_handlers):
        async with _async_client(fastapi_app) as client:
            shared_log = fastapi_app.state.deps.action_log
            with patch.object(shared_log, "emit", wraps=shared_log.emit) as shared_emit:
                sids = [await _amint(client) for _ in range(2)]
                for sid in sids:
                    response = await client.post("/chat", json={"session_id": sid, "message": "A"})
                    assert response.status_code == 200  # noqa: S101 pytest assertion
                    await _until(lambda sid=sid: bool(fastapi_app.state.sessions[sid].history))

    assert len(turn_logs) == 2  # noqa: S101 pytest assertion
    emitted_sids = [c.args[0]["session_id"] for c in shared_emit.call_args_list]
    assert emitted_sids == [sids[0]] * 2 + [sids[1]] * 2, "both turns delegate to the one log"  # noqa: S101 pytest assertion
    log_dir = tmp_path / "logs"
    assert sorted(p.name for p in log_dir.iterdir()) == sorted(f"{sid}.jsonl" for sid in sids)  # noqa: S101 pytest assertion
    for sid in sids:
        rows = [json.loads(line) for line in (log_dir / f"{sid}.jsonl").read_text().splitlines()]
        assert {r["session_id"] for r in rows} == {sid}  # noqa: S101 pytest assertion
        # The app shut down when the client closed, so each live session is sealed.
        assert [r["kind"] for r in rows] == ["requested", "outcome", "session_seal"]  # noqa: S101 pytest assertion
        assert rows[0]["action_id"] == rows[1]["action_id"]  # noqa: S101 pytest assertion
        assert rows[2]["reason"] == "web_shutdown"  # noqa: S101 pytest assertion


def test_evicted_session_cost_row_goes_through_the_shared_log_to_its_own_file(
    tmp_path: Path,
) -> None:
    client, clock = _make_clocked_client(tmp_path)
    stale_sid = _mint(client)
    _record_tail(_app_state(client).sessions[stale_sid])
    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    shared_log = _app_state(client).deps.action_log

    with patch.object(shared_log, "emit", wraps=shared_log.emit) as shared_emit:
        fresh_sid = _mint(client)  # runs the eviction sweep

    assert [c.args[0]["kind"] for c in shared_emit.call_args_list] == [  # noqa: S101 pytest assertion
        "session_cost",
        "session_seal",
    ]
    _assert_one_evicted_session_cost_row(shared_log, stale_sid)
    assert not (tmp_path / "logs" / f"{fresh_sid}.jsonl").exists()  # noqa: S101 pytest assertion


# ---------- Session eviction (bounded per-session state) ----------


def test_idle_session_evicted_together(tmp_path: Path) -> None:
    """An idle session past the TTL is evicted — the whole record disappears together.

    Regression: five parallel dicts made partial eviction a live hazard (a
    session could keep a stale meter or option cache). Consolidating into one
    `_SessionState` record means eviction is one dict.pop, never a partial one.
    """
    from datetime import UTC, datetime

    from agentic_cab.adapters.clock import FrozenClock

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    fastapi_app = _app_with(tmp_path, clock=clock)
    client = _client(fastapi_app, raise_server_exceptions=False)

    idle_sid = _mint(client)
    client.post("/chat", json={"session_id": idle_sid, "message": "hi"})
    assert idle_sid in fastapi_app.state.sessions  # noqa: S101 pytest assertion

    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    # Any subsequent mint or /chat call runs the eviction sweep first.
    _mint(client)

    assert idle_sid not in fastapi_app.state.sessions, "the whole session record must be gone"  # noqa: S101 pytest assertion


def test_session_touched_within_ttl_survives(tmp_path: Path) -> None:
    """A session touched within the idle TTL is not evicted."""
    from datetime import UTC, datetime

    from agentic_cab.adapters.clock import FrozenClock

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    fastapi_app = _app_with(tmp_path, clock=clock)
    client = _client(fastapi_app, raise_server_exceptions=False)

    kept_sid = _mint(client)
    client.post("/chat", json={"session_id": kept_sid, "message": "hi"})
    clock.tick(timedelta(minutes=30))
    other_sid = _mint(client)
    client.post("/chat", json={"session_id": other_sid, "message": "hi"})

    assert kept_sid in fastapi_app.state.sessions  # noqa: S101 pytest assertion


def test_exceeding_max_sessions_evicts_lru_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Once `_MAX_SESSIONS` is exceeded, the least-recently-used session goes first.

    Also a guard: the scenario stays fast and never logs an exception or traceback.
    """
    from datetime import UTC, datetime

    from agentic_cab.adapters.clock import FrozenClock

    started = time.perf_counter()
    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    fastapi_app = _app_with(tmp_path, clock=clock)
    client = _client(fastapi_app, raise_server_exceptions=False)
    sessions = fastapi_app.state.sessions

    with capture_logs() as events:
        minted = []
        for _ in range(_MAX_SESSIONS):
            minted.append(_mint(client))
            clock.tick(timedelta(seconds=1))
        assert len(sessions) == _MAX_SESSIONS  # noqa: S101 pytest assertion

        # A brand-new session pushes the count to _MAX_SESSIONS + 1; the sweep at
        # its entry still saw exactly the cap, so no eviction happens yet.
        newest = _mint(client)
        clock.tick(timedelta(seconds=1))
        assert len(sessions) == _MAX_SESSIONS + 1  # noqa: S101 pytest assertion

        # Touching an existing session runs the sweep again, which now sees
        # _MAX_SESSIONS + 1 and evicts the LRU session (the first minted, oldest
        # last_used_at) before touching its own state — /chat never grows the dict.
        response = client.post("/chat", json={"session_id": newest, "message": "hi again"})
        assert response.status_code == 200  # noqa: S101 pytest assertion

        # The turn runs as a background task: wait for it to log before the
        # capture block closes, or the `done` check below could miss it.
        deadline = time.perf_counter() + 1.5
        while time.perf_counter() < deadline and not any(
            e.get("event") == "web.chat.task.done" for e in events
        ):
            time.sleep(0.01)

    elapsed = time.perf_counter() - started
    assert minted[0] not in sessions, "least-recently-used session should be evicted first"  # noqa: S101 pytest assertion
    assert newest in sessions  # noqa: S101 pytest assertion
    assert len(sessions) == _MAX_SESSIONS  # noqa: S101 pytest assertion

    bad = [
        e
        for e in events
        if e.get("exc_info") or "exception" in e or e.get("log_level") in {"error", "critical"}
    ]
    assert not bad, f"unexpected error events: {bad}"  # noqa: S101 pytest assertion
    done = [e for e in events if e.get("event") == "web.chat.task.done"]
    assert done, "the /chat turn must log web.chat.task.done"  # noqa: S101 pytest assertion
    assert all(e.get("exc") is None for e in done)  # noqa: S101 pytest assertion
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err  # noqa: S101 pytest assertion
    stdlib_errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not stdlib_errors, f"unexpected stdlib ERROR records: {stdlib_errors}"  # noqa: S101 pytest assertion
    assert elapsed < 2.0, f"eviction scenario took {elapsed:.2f}s"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_pinned_session_with_pending_confirmation_survives_eviction(
    tmp_path: Path,
) -> None:
    """A session with an unresolved pending confirmation is never evicted.

    Evicting it would strand a human waiting at the gate. We drive this via
    the real `WebConfirmationChannel.request()` / `_evict_stale_sessions`
    path rather than poking a parallel registry.
    """
    from datetime import UTC, datetime

    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.clock import FrozenClock
    from agentic_cab.adapters.state_store import SqliteStateStore
    from agentic_cab.core.ports import ConfirmationRequest

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()

    sessions: SessionRegistry = {}
    bus = SessionEventBus()
    state = _create_session(
        "sess-pinned",
        sessions=sessions,
        bus=bus,
        store=store,
        clock=clock,
        model_runtimes=_offline_runtimes(),
    )
    req = ConfirmationRequest(
        subject_id="draft-pinned",
        subject_kind="draft",
        summary="Book UberX $12.00 from A to B",
        fingerprint="b" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=clock.now() + timedelta(hours=2),
    )
    task = asyncio.ensure_future(state.channel.request(req))
    await asyncio.sleep(0)  # let the future register

    # Push well past the idle TTL — the pinned session must survive.
    clock.tick(_SESSION_IDLE_TTL + timedelta(hours=1))
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    _evict_stale_sessions(clock, sessions=sessions, bus=bus, log=log)
    assert "sess-pinned" in sessions  # noqa: S101 pytest assertion

    # It must also survive an LRU sweep even once the cap is exceeded — the
    # pinned session has the oldest last_used_at of the lot, so it would be
    # the first LRU candidate if it weren't filtered out.
    for i in range(_MAX_SESSIONS + 5):
        _create_session(
            f"sess-filler-{i}",
            sessions=sessions,
            bus=bus,
            store=store,
            clock=clock,
            model_runtimes=_offline_runtimes(),
        )
    _evict_stale_sessions(clock, sessions=sessions, bus=bus, log=log)
    assert "sess-pinned" in sessions  # noqa: S101 pytest assertion
    assert len(sessions) <= _MAX_SESSIONS + 1  # +1 for the pinned session itself  # noqa: S101 pytest assertion

    # Clean up: resolve so the awaited task doesn't dangle past the test.
    state.channel.resolve("draft-pinned", approved=False)
    await asyncio.wait_for(task, timeout=2.0)


def test_evicted_session_id_is_rejected_with_403(tmp_path: Path) -> None:
    """Re-using a session id after eviction is refused; the client must mint again."""
    from datetime import UTC, datetime

    from agentic_cab.adapters.clock import FrozenClock

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    fastapi_app = _app_with(tmp_path, clock=clock)
    client = _client(fastapi_app, raise_server_exceptions=False)

    sid = _mint(client)
    assert client.post("/chat", json={"session_id": sid, "message": "hi"}).status_code == 200  # noqa: S101 pytest assertion
    stale_token = client.cookies.get(f"cab_session_8000_{sid}")
    assert stale_token  # noqa: S101 pytest assertion

    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    _mint(client)
    assert sid not in fastapi_app.state.sessions  # noqa: S101 pytest assertion

    # Even presenting the old, once-valid token, the session is gone for good.
    client.cookies.set(f"cab_session_8000_{sid}", stale_token)
    response = client.post("/chat", json={"session_id": sid, "message": "hi again"})
    assert response.status_code == 403  # noqa: S101 pytest assertion
    assert sid not in fastapi_app.state.sessions  # noqa: S101 pytest assertion


# ---------- SSE stream lifecycle and bus cleanup ----------
#
# `_event_stream` is driven directly with anext/aclose: TestClient and httpx's
# ASGI transport deadlock on an infinite SSE body (see
# test_get_events_route_is_registered).


async def test_event_stream_close_removes_bus_entry(tmp_path: Path) -> None:
    fastapi_app = _new_app(tmp_path)
    bus = fastapi_app.state.bus
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        stream = _event_stream(bus, fastapi_app.state.sessions[sid].channel, sid)
        first = asyncio.ensure_future(anext(stream))
        await await_subscribers(bus, sid, 1)

        bus.publish(sid, {"kind": "action_log", "seq": 1})
        event = await asyncio.wait_for(first, timeout=2.0)
        assert json.loads(event["data"]) == {"kind": "action_log", "seq": 1}  # noqa: S101 pytest assertion

        await stream.aclose()
        assert bus.session_count() == 0  # noqa: S101 pytest assertion


async def test_event_stream_replays_pending_confirmation_to_late_subscriber(
    tmp_path: Path,
) -> None:
    """A prompt published while no stream was open still reaches the next stream."""
    fastapi_app = _new_app(tmp_path)
    bus = fastapi_app.state.bus
    async with _async_client(fastapi_app) as client:
        sid = await _amint(client)
        channel = fastapi_app.state.sessions[sid].channel
        task = asyncio.ensure_future(channel.request(_confirmation_req("draft-late")))
        await _await_pending(channel)
        assert bus.session_count() == 0, "published into an empty bus"  # noqa: S101 pytest assertion

        stream = _event_stream(bus, channel, sid)
        event = json.loads((await asyncio.wait_for(anext(stream), timeout=2.0))["data"])
        assert event["kind"] == "pending_confirmation"  # noqa: S101 pytest assertion
        assert event["subject_id"] == "draft-late"  # noqa: S101 pytest assertion

        # Live rows follow the replay on the same stream.
        bus.publish(sid, {"kind": "action_log"})
        live = json.loads((await asyncio.wait_for(anext(stream), timeout=2.0))["data"])
        assert live == {"kind": "action_log"}  # noqa: S101 pytest assertion

        await stream.aclose()
        channel.resolve("draft-late", approved=False)
        await asyncio.wait_for(task, timeout=3.0)


async def test_event_stream_never_replays_another_sessions_prompt(tmp_path: Path) -> None:
    fastapi_app = _new_app(tmp_path)
    bus = fastapi_app.state.bus
    async with (
        _async_client(fastapi_app) as client_a,
        _async_client(fastapi_app, lifespan=False) as client_b,
    ):
        sid_a = await _amint(client_a)
        sid_b = await _amint(client_b)
        channel_b = fastapi_app.state.sessions[sid_b].channel
        task = asyncio.ensure_future(channel_b.request(_confirmation_req("draft-of-b")))
        await _await_pending(channel_b)

        stream_a = _event_stream(bus, fastapi_app.state.sessions[sid_a].channel, sid_a)
        first = asyncio.ensure_future(anext(stream_a))
        await await_subscribers(bus, sid_a, 1)
        bus.publish(sid_a, {"kind": "marker"})
        event = json.loads((await asyncio.wait_for(first, timeout=2.0))["data"])
        assert event == {"kind": "marker"}, "B's prompt must never reach A's stream"  # noqa: S101 pytest assertion

        await stream_a.aclose()
        channel_b.resolve("draft-of-b", approved=False)
        await asyncio.wait_for(task, timeout=3.0)


# ---------- Error contract: generic message + correlation id ----------

_CID = _ulid(99)


def _app_with_fixed_cid(tmp_path: Path) -> FastAPI:
    return _app_with(tmp_path, correlation_ids=lambda: _CID)


async def test_chat_turn_failure_publishes_generic_error_with_correlation_id(
    tmp_path: Path,
) -> None:
    async def _failing_run_turn(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("internal-detail-x")

    fastapi_app = _app_with_fixed_cid(tmp_path)
    bus = fastapi_app.state.bus
    with (
        patch("agentic_cab.web.app.run_turn", new=_failing_run_turn),
        capture_logs() as logs,
    ):
        async with _async_client(fastapi_app) as client:
            sid = await _amint(client)
            with bus.open(sid) as sub:
                response = await client.post("/chat", json={"session_id": sid, "message": "hi"})
                assert response.status_code == 200  # noqa: S101 pytest assertion
                row = await asyncio.wait_for(anext(sub), timeout=2.0)

    assert row == {"kind": "error", "message": "internal error", "correlation_id": _CID}  # noqa: S101 pytest assertion
    assert "internal-detail" not in json.dumps(row)  # noqa: S101 pytest assertion
    errors = [e for e in logs if e["event"] == "web.chat.error"]
    assert len(errors) == 1  # noqa: S101 pytest assertion
    assert errors[0]["correlation_id"] == _CID  # noqa: S101 pytest assertion
    assert errors[0]["session_id"] == sid  # noqa: S101 pytest assertion
    assert errors[0]["exc_info"] is True  # traceback goes to structlog only  # noqa: S101 pytest assertion


def test_app_js_error_branch_renders_correlation_id() -> None:
    js = (Path(__file__).resolve().parents[2] / "src/agentic_cab/web/static/app.js").read_text(
        encoding="utf-8"
    )
    branch = js[js.index('row.kind === "error"') :]
    branch = branch[: branch.index("} else")]
    assert "row.correlation_id" in branch  # noqa: S101 pytest assertion
    assert '"[error] internal error (ref "' in branch  # noqa: S101 pytest assertion
    assert "row.message" not in branch, "server text is never rendered"  # noqa: S101 pytest assertion
    assert "innerHTML =" not in js  # noqa: S101 pytest assertion


def test_unhandled_route_error_returns_generic_500_with_correlation_id(tmp_path: Path) -> None:
    client = _client(_app_with_fixed_cid(tmp_path), raise_server_exceptions=False)
    sid = _mint(client)
    with (
        patch(
            "agentic_cab.adapters.action_log.JSONLActionLog.read",
            side_effect=RuntimeError("internal-detail-x"),
        ),
        capture_logs() as logs,
    ):
        response = client.get(f"/sessions/{sid}/log")

    assert response.status_code == 500  # noqa: S101 pytest assertion
    assert response.json() == {"detail": "internal error", "correlation_id": _CID}  # noqa: S101 pytest assertion
    assert "internal-detail" not in response.text  # noqa: S101 pytest assertion
    errors = [e for e in logs if e["event"] == "web.unhandled_error"]
    assert len(errors) == 1  # noqa: S101 pytest assertion
    assert errors[0]["correlation_id"] == _CID  # noqa: S101 pytest assertion
    assert errors[0]["method"] == "GET"  # noqa: S101 pytest assertion
    assert errors[0]["path"] == f"/sessions/{sid}/log"  # noqa: S101 pytest assertion
    assert errors[0]["exc_info"]  # noqa: S101 pytest assertion


async def test_confirmation_404_does_not_echo_subject_id(tmp_path: Path) -> None:
    async with _async_client(_new_app(tmp_path)) as client:
        sid = await _amint(client)
        response = await client.post(
            f"/sessions/{sid}/confirmations/probe-subject-123", json={"approved": True}
        )
    assert response.status_code == 404  # noqa: S101 pytest assertion
    assert response.json() == {"detail": "no pending confirmation"}  # noqa: S101 pytest assertion
    assert "probe-subject-123" not in response.text  # noqa: S101 pytest assertion


def test_idle_eviction_closes_session_bus_entry(tmp_path: Path) -> None:
    client, clock = _make_clocked_client(tmp_path)
    bus = _app_state(client).bus
    sid = _mint(client)
    bus.open(sid)
    bus.open(sid)

    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    _mint(client)  # runs the eviction sweep

    assert sid not in _app_state(client).sessions  # noqa: S101 pytest assertion
    assert bus.subscriber_count(sid) == 0  # noqa: S101 pytest assertion
    assert bus.session_count() == 0  # noqa: S101 pytest assertion


def test_lru_eviction_closes_session_bus_entry(tmp_path: Path) -> None:
    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.state_store import SqliteStateStore

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()
    sessions: SessionRegistry = {}
    bus = SessionEventBus()
    sids = [_ulid(i) for i in range(_MAX_SESSIONS + 1)]
    for sid in sids:
        _create_session(
            sid,
            sessions=sessions,
            bus=bus,
            store=store,
            clock=clock,
            model_runtimes=_offline_runtimes(),
        )
        clock.tick(timedelta(seconds=1))
    bus.open(sids[0])  # least recently used: evicted
    bus.open(sids[1])  # survives

    _evict_stale_sessions(
        clock, sessions=sessions, bus=bus, log=JSONLActionLog(log_dir=tmp_path / "logs")
    )

    assert sids[0] not in sessions  # noqa: S101 pytest assertion
    assert bus.subscriber_count(sids[0]) == 0  # noqa: S101 pytest assertion
    assert bus.subscriber_count(sids[1]) == 1  # noqa: S101 pytest assertion
    assert bus.session_count() == 1  # noqa: S101 pytest assertion


# ---------- Eviction records the session tail as session_cost ----------

# cost = input * 500 + output * 2_500 microcents (claude-opus-4-7, core/constants.py).
_TAIL_CALLS = ((100, 10, 75_000), (200, 20, 150_000))
_TAIL_TOTAL_MICROCENTS = 225_000


def _record_tail(state: _SessionState) -> None:
    from agentic_cab.core.constants import MODEL_ID
    from agentic_cab.core.types import LLMCall

    for input_tokens, output_tokens, cost in _TAIL_CALLS:
        state.meter.record(
            LLMCall(
                provider="anthropic",
                model=MODEL_ID,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_microcents=cost,
                latency_ms=0,
                cost_basis="billed",
            )
        )


def _assert_one_evicted_session_cost_row(log: ActionLog, sid: str) -> None:
    rows = log.read(sid)
    assert [r["kind"] for r in rows] == ["session_cost", "session_seal"]  # noqa: S101 pytest assertion
    assert rows[0]["reason"] == "web_evicted"  # noqa: S101 pytest assertion
    assert rows[1]["reason"] == "web_evicted"  # noqa: S101 pytest assertion
    assert rows[1]["final_hash"] == rows[0]["row_hash"]  # noqa: S101 pytest assertion
    assert rows[0]["cost_microcents_since_last_action"] == _TAIL_TOTAL_MICROCENTS  # noqa: S101 pytest assertion
    calls = rows[0]["llm_calls_since_last_action"]
    assert [(c["input_tokens"], c["output_tokens"]) for c in calls] == [(100, 10), (200, 20)]  # noqa: S101 pytest assertion


def test_idle_eviction_records_meter_tail_as_session_cost(tmp_path: Path) -> None:
    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.state_store import SqliteStateStore

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    sessions: SessionRegistry = {}
    bus = SessionEventBus()
    sid = _ulid(1)
    _record_tail(
        _create_session(
            sid,
            sessions=sessions,
            bus=bus,
            store=store,
            clock=clock,
            model_runtimes=_offline_runtimes(),
        )
    )

    clock.tick(_SESSION_IDLE_TTL + timedelta(seconds=1))
    _evict_stale_sessions(clock, sessions=sessions, bus=bus, log=log)

    assert sid not in sessions  # noqa: S101 pytest assertion
    _assert_one_evicted_session_cost_row(log, sid)


def test_lru_eviction_records_meter_tail_as_session_cost(tmp_path: Path) -> None:
    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.state_store import SqliteStateStore

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    sessions: SessionRegistry = {}
    bus = SessionEventBus()
    sids = [_ulid(i) for i in range(_MAX_SESSIONS + 1)]
    for sid in sids:
        _create_session(
            sid,
            sessions=sessions,
            bus=bus,
            store=store,
            clock=clock,
            model_runtimes=_offline_runtimes(),
        )
        clock.tick(timedelta(seconds=1))
    _record_tail(sessions[sids[0]])  # least recently used: evicted

    _evict_stale_sessions(clock, sessions=sessions, bus=bus, log=log)

    assert sids[0] not in sessions  # noqa: S101 pytest assertion
    _assert_one_evicted_session_cost_row(log, sids[0])
    # Surviving sessions are not drained, and an empty meter writes no row.
    assert log.read(sids[1]) == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_pinned_session_emits_no_session_cost_on_eviction_sweep(tmp_path: Path) -> None:
    from agentic_cab.adapters.action_log import JSONLActionLog
    from agentic_cab.adapters.state_store import SqliteStateStore

    clock = FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC))
    store = SqliteStateStore(db_path=tmp_path / "state.db", check_same_thread=False)
    store.apply_schema()
    log = JSONLActionLog(log_dir=tmp_path / "logs")
    sessions: SessionRegistry = {}
    bus = SessionEventBus()
    sid = _ulid(1)
    state = _create_session(
        sid,
        sessions=sessions,
        bus=bus,
        store=store,
        clock=clock,
        model_runtimes=_offline_runtimes(),
    )
    _record_tail(state)
    req = ConfirmationRequest(
        subject_id="draft-pinned",
        subject_kind="draft",
        summary="Book UberX $12.00 from A to B",
        fingerprint="c" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=clock.now() + timedelta(hours=2),
    )
    task = asyncio.ensure_future(state.channel.request(req))
    await asyncio.sleep(0)

    clock.tick(_SESSION_IDLE_TTL + timedelta(hours=1))
    for i in range(_MAX_SESSIONS + 5):
        _create_session(
            _ulid(100 + i),
            sessions=sessions,
            bus=bus,
            store=store,
            clock=clock,
            model_runtimes=_offline_runtimes(),
        )
    _evict_stale_sessions(clock, sessions=sessions, bus=bus, log=log)

    assert sid in sessions  # noqa: S101 pytest assertion
    assert [  # noqa: S101 pytest assertion
        r for r in log.read(sid) if r["kind"] in ("session_cost", "session_seal")
    ] == []
    assert len(state.meter.drain()) == len(_TAIL_CALLS), "a pinned session keeps its meter"  # noqa: S101 pytest assertion

    state.channel.resolve("draft-pinned", approved=False)
    await asyncio.wait_for(task, timeout=2.0)


def test_app_shutdown_seals_live_sessions(tmp_path: Path) -> None:
    """Server shutdown is a session end too: every live session with rows gets a seal."""
    from agentic_cab.core.audit_chain import verify_chain

    fastapi_app = _app_with(tmp_path, clock=FrozenClock(start=datetime(2026, 1, 1, tzinfo=UTC)))
    with TestClient(fastapi_app, base_url=_LOOPBACK_BASE_URL) as client:
        active, idle = _mint(client), _mint(client)
        fastapi_app.state.deps.action_log.emit(
            {"session_id": active, "action_id": _ulid(9), "kind": "requested"}
        )

    log_dir = tmp_path / "logs"
    lines = (log_dir / f"{active}.jsonl").read_text().splitlines()
    seal = json.loads(lines[-1])
    assert seal["kind"] == "session_seal"  # noqa: S101 pytest assertion
    assert seal["reason"] == "web_shutdown"  # noqa: S101 pytest assertion
    assert verify_chain(active, lines).status == "ok"  # noqa: S101 pytest assertion
    assert not (log_dir / f"{idle}.jsonl").exists()  # noqa: S101 pytest assertion


@pytest.mark.parametrize("route", ["sessions", "chat"])
def test_failing_session_cost_emit_still_evicts_and_does_not_fail_the_request(
    tmp_path: Path, route: str
) -> None:
    """Eviction runs inside another user's request; a broken log must not 500 it.

    The stale session is still fully evicted (state and bus entry), and the
    request that triggered the sweep succeeds.
    """
    from tests.unit._cost_helpers import SessionCostFailingLog

    # The app's one action log is built in its lifespan, which the client starts.
    with patch("agentic_cab.composition.JSONLActionLog", SessionCostFailingLog):
        client, clock = _make_clocked_client(tmp_path)
    sessions, bus = _app_state(client).sessions, _app_state(client).bus
    stale_sid = _mint(client)
    _record_tail(sessions[stale_sid])
    bus.open(stale_sid)
    clock.tick(_SESSION_IDLE_TTL)
    caller_sid = _mint(client)  # stale_sid is exactly at the TTL: not yet evicted
    clock.tick(timedelta(seconds=1))
    assert stale_sid in sessions  # noqa: S101 pytest assertion

    if route == "sessions":
        response = client.post("/sessions")
    else:
        response = client.post("/chat", json={"session_id": caller_sid, "message": "hi"})

    assert response.status_code == 200  # noqa: S101 pytest assertion
    assert stale_sid not in sessions  # noqa: S101 pytest assertion
    assert bus.subscriber_count(stale_sid) == 0  # noqa: S101 pytest assertion
    assert caller_sid in sessions  # noqa: S101 pytest assertion


def test_unknown_session_ids_do_not_grow_bus_memory(app: TestClient) -> None:
    bus = _app_state(app).bus
    unknown = [_ulid(1000 + i) for i in range(50)]
    for sid in unknown:
        assert app.get("/events", params={"session_id": sid}).status_code == 403  # noqa: S101 pytest assertion
        bus.publish(sid, {"kind": "action_log"})
    assert bus.session_count() == 0  # noqa: S101 pytest assertion
    assert not _app_state(app).sessions  # noqa: S101 pytest assertion
