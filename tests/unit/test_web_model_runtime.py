"""The web surface on the `ModelRuntime` port: one runtime per session, never blocking.

Driven through `httpx.AsyncClient` + `ASGITransport` on the test's own event
loop, so the chat turn's background task and the other routes share one loop.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.composition import ModelRuntimes
from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable
from agentic_cab.web.app import _evict_session, create_app

_BASE_URL = "http://127.0.0.1:8000"


class _ParkingRuntime:
    """Each turn waits for `release`, then answers; records which instance ran."""

    def __init__(self, release: asyncio.Event, entered: asyncio.Event) -> None:
        self.release = release
        self.entered = entered
        self.turns = 0
        self.closed = 0

    def close(self) -> None:
        self.closed += 1

    async def run_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
        clock: Clock,
    ) -> tuple[str, list[dict[str, Any]]]:
        self.turns += 1
        self.entered.set()
        await self.release.wait()
        return f"reply {self.turns}", [*history, {"role": "user", "content": user_message}]


class _Source:
    def __init__(self, *, released: bool) -> None:
        self.release = asyncio.Event()
        if released:
            self.release.set()
        self.entered = asyncio.Event()
        self.built: list[_ParkingRuntime] = []

    def new(self) -> ModelRuntime:
        runtime = _ParkingRuntime(self.release, self.entered)
        self.built.append(runtime)
        return runtime

    def runtimes(self) -> ModelRuntimes:
        async def _aclose() -> None:
            return None

        return ModelRuntimes(new=self.new, aclose=_aclose)


def _offline_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(503)))


def _app(tmp_path: Path, source: _Source) -> FastAPI:
    return create_app(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=tmp_path / "fixtures",
        model_runtimes_factory=source.runtimes,
        http_client_factory=_offline_http,
    )


@contextlib.asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE_URL) as client,
    ):
        yield client


async def _mint(client: httpx.AsyncClient) -> str:
    response = await client.post("/sessions")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    return response.json()["session_id"]


async def _chat(client: httpx.AsyncClient, sid: str, message: str = "hi") -> None:
    response = await client.post("/chat", json={"session_id": sid, "message": message})
    assert response.status_code == 200  # noqa: S101 pytest assertion


async def _until(predicate: Any, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_turns_reuse_the_session_runtime_and_sessions_get_their_own(
    tmp_path: Path,
) -> None:
    source = _Source(released=True)
    app = _app(tmp_path, source)
    async with _client(app) as client:
        sid_a = await _mint(client)
        sid_b = await _mint(client)
        await _chat(client, sid_a, "one")
        await _until(lambda: len(app.state.sessions[sid_a].history) == 1)
        await _chat(client, sid_a, "two")
        await _until(lambda: len(app.state.sessions[sid_a].history) == 2)
        await _chat(client, sid_b)
        await _until(lambda: len(app.state.sessions[sid_b].history) == 1)

        runtime_a = app.state.sessions[sid_a].model_runtime
        runtime_b = app.state.sessions[sid_b].model_runtime

    assert source.built == [runtime_a, runtime_b]  # noqa: S101 pytest assertion
    assert runtime_a.turns == 2  # noqa: S101 pytest assertion
    assert runtime_b.turns == 1  # noqa: S101 pytest assertion


async def test_a_pending_model_call_does_not_block_the_event_loop(tmp_path: Path) -> None:
    """While the session's turn is parked inside the model runtime, another route
    on the same loop still answers; once released, the reply is published."""
    source = _Source(released=False)
    app = _app(tmp_path, source)
    async with _client(app) as client:
        sid = await _mint(client)
        with app.state.bus.open(sid) as sub:
            await _chat(client, sid)
            await asyncio.wait_for(source.entered.wait(), timeout=5)

            log = await asyncio.wait_for(client.get(f"/sessions/{sid}/log"), timeout=5)
            assert log.status_code == 200  # noqa: S101 pytest assertion
            assert not source.release.is_set()  # noqa: S101 pytest assertion

            source.release.set()
            event = await asyncio.wait_for(anext(sub), timeout=5)

    assert event == {"kind": "agent_reply", "text": "reply 1"}  # noqa: S101 pytest assertion


async def test_shutdown_closes_every_live_session_runtime(tmp_path: Path) -> None:
    source = _Source(released=True)
    app = _app(tmp_path, source)
    async with _client(app) as client:
        await _mint(client)
        await _mint(client)
        assert [r.closed for r in source.built] == [0, 0]  # noqa: S101 pytest assertion

    assert [r.closed for r in source.built] == [1, 1]  # noqa: S101 pytest assertion


async def test_eviction_closes_the_session_runtime(tmp_path: Path) -> None:
    source = _Source(released=True)
    app = _app(tmp_path, source)
    async with _client(app) as client:
        sid = await _mint(client)
        (runtime,) = source.built
        _evict_session(
            sid,
            sessions=app.state.sessions,
            bus=app.state.bus,
            clock=FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC)),
            log=app.state.deps.action_log,
            reason="idle",
        )
        assert runtime.closed == 1  # noqa: S101 pytest assertion
        assert sid not in app.state.sessions  # noqa: S101 pytest assertion

    assert runtime.closed == 1  # noqa: S101 pytest assertion
