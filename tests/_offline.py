"""Keep a scenario run offline: no network, and no real Claude Code config dir.

Geocoding then comes only from `fixtures/geocode`, and the SDK runtime's close
(which deletes Claude Code transcripts) works under `work_dir`, never `~/.claude`.
Tests get this through the `offline_runner` fixture (tests/conftest.py); the seed
script (`tests/_seed_recordings.py`) through `pytest.MonkeyPatch.context()`.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from agentic_cab.scenarios import runner

_RealAsyncClient = httpx.AsyncClient


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline run made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


def go_offline(monkeypatch: pytest.MonkeyPatch, work_dir: Path) -> None:
    """Patch the runner's HTTP client to refuse every request and point
    `CLAUDE_CONFIG_DIR` under `work_dir`; `monkeypatch` undoes both."""
    monkeypatch.setattr(runner.httpx, "AsyncClient", _offline_client)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work_dir / "claude-config"))
