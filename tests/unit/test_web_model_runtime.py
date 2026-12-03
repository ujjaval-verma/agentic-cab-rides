"""The web surface drives the model through one `ModelRuntime` per session.

A session's runtime is built lazily on its first POST /chat and reused for every
later turn (the SDK runtime keeps the resumed Claude Code session on it). A
turn parked inside the model call must leave the event loop free to serve other
routes (criterion: no model call blocks the web event loop).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

import agentic_cab.web.app as app_module
from agentic_cab.core.ports import Clock, CostMeter, ToolCallable
from agentic_cab.web.app import _sessions, create_app
from agentic_cab.web.sse import SessionEventBus

_BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture(autouse=True)
def _isolated_sessions() -> Iterator[None]:
    _sessions.clear()
    yield
    _sessions.clear()


@pytest.fixture(autouse=True)
def bus(monkeypatch: pytest.MonkeyPatch) -> SessionEventBus:
    fresh = SessionEventBus()
    monkeypatch.setattr(app_module, "_bus", fresh)
    return fresh


class _Runtime:
    """A ModelRuntime that optionally parks inside the model call until released."""

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.turns = 0
        self.parked = asyncio.Event()
        self._gate = gate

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
        del tools, handlers, meter, clock
        self.parked.set()
        if self._gate is not None:
            await self._gate.wait()
        self.turns += 1
        return f"reply {self.turns}", [*history, {"role": "user", "content": user_message}]


def _client(tmp_path: Path, factory: Any) -> httpx.AsyncClient:
    app = create_app(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        geocode_fixtures_dir=tmp_path / "fixtures",
        model_runtime_factory=factory,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE_URL)


async def _mint(client: httpx.AsyncClient) -> str:
    response = await client.post("/sessions")
    assert response.status_code == 200  # noqa: S101 pytest assertion
    return response.json()["session_id"]


async def _chat(client: httpx.AsyncClient, sid: str) -> None:
    response = await client.post("/chat", json={"session_id": sid, "message": "hi"})
    assert response.status_code == 200  # noqa: S101 pytest assertion


async def _until(predicate: Any, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_one_runtime_per_session_reused_across_turns(tmp_path: Path) -> None:
    built: list[_Runtime] = []

    def _factory() -> _Runtime:
        built.append(_Runtime())
        return built[-1]

    async with _client(tmp_path, _factory) as client:
        first = await _mint(client)
        second = await _mint(client)
        assert built == []  # lazy: no runtime before the first turn  # noqa: S101 pytest assertion

        await _chat(client, first)
        await _until(lambda: sum(r.turns for r in built) == 1)
        await _chat(client, first)
        await _until(lambda: sum(r.turns for r in built) == 2)
        await _chat(client, second)
        await _until(lambda: sum(r.turns for r in built) == 3)

    assert len(built) == 2  # noqa: S101 pytest assertion
    assert built[0].turns == 2  # noqa: S101 pytest assertion
    assert built[1].turns == 1  # noqa: S101 pytest assertion
    assert _sessions[first].runtime is built[0]  # noqa: S101 pytest assertion
    assert _sessions[second].runtime is built[1]  # noqa: S101 pytest assertion


async def test_a_parked_model_call_leaves_the_event_loop_free(
    tmp_path: Path, bus: SessionEventBus
) -> None:
    gate = asyncio.Event()
    runtime = _Runtime(gate)

    async with _client(tmp_path, lambda: runtime) as client:
        sid = await _mint(client)
        with bus.open(sid) as sub:
            await _chat(client, sid)
            await asyncio.wait_for(runtime.parked.wait(), timeout=2.0)

            log = await asyncio.wait_for(client.get(f"/sessions/{sid}/log"), timeout=2.0)
            assert log.status_code == 200  # noqa: S101 pytest assertion
            assert runtime.turns == 0  # still parked  # noqa: S101 pytest assertion

            gate.set()
            row = await asyncio.wait_for(anext(sub), timeout=2.0)

    assert row == {"kind": "agent_reply", "text": "reply 1"}  # noqa: S101 pytest assertion
