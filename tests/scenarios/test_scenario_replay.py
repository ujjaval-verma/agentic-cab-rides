"""Every scenario under `scenarios/` runs end-to-end offline, from its model recording.

No `scenario` marker on purpose: `make test-fast`, `make test`, `make test-scenarios`
and CI all run these. Each scenario replays `fixtures/model/<name>/` through the
real runner, catalog handlers and `ScriptedConfirmationChannel`: no model, no key,
no quota, no network. Its YAML invariants must hold and every recorded turn must be
used up (the runner checks that). A missing or stale recording fails here.

Scripted seeds (`source: scripted-seed`) must also be current: regenerating one in a
temporary directory, through the same recording path, must reproduce the committed
files byte for byte (`tests/_seed_recordings.py`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.composition import MODEL_FIXTURES_DIR
from agentic_cab.scenarios import runner
from agentic_cab.scenarios.invariants import evaluate
from tests._seed_recordings import write_seed

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIOS = _REPO_ROOT / "scenarios"
_PATHS = sorted(_SCENARIOS.glob("*.yaml"))
_NAMES = [p.stem for p in _PATHS]
_RealAsyncClient = httpx.AsyncClient


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(runner.httpx, "AsyncClient", _offline_client)
    # A replayed run never starts Claude Code; a seed run's fake CLI cleanup stays in tmp.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


def _rows(log_dir: Path, session_id: str) -> list[dict[str, Any]]:
    text = (log_dir / f"{session_id}.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_path", _PATHS, ids=_NAMES)
async def test_scenario_invariants_hold_under_replay(scenario_path: Path, tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    session_id = await runner.run_scenario(
        scenario_path,
        data_dir=tmp_path / "data",
        log_dir=log_dir,
        replay_fixtures_dir=MODEL_FIXTURES_DIR,
    )
    spec = yaml.safe_load(scenario_path.read_text())
    results = evaluate(_rows(log_dir, session_id), spec["invariants"])
    failures = [(kind, params) for kind, ok, params in results if not ok]
    assert not failures, f"invariant failures: {failures}"  # noqa: S101 pytest assertion


def test_every_scenario_has_a_recording_and_no_recording_is_orphaned() -> None:
    recorded = sorted(p.parent.name for p in MODEL_FIXTURES_DIR.glob("*/manifest.json"))
    assert recorded == _NAMES  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _NAMES)
async def test_scripted_seed_recordings_are_current(name: str, tmp_path: Path) -> None:
    committed = MODEL_FIXTURES_DIR / name
    manifest = json.loads((committed / "manifest.json").read_text())
    if manifest["source"] != "scripted-seed":
        pytest.skip("a live recording; only `make record` regenerates it")
    regenerated = await write_seed(name, fixtures_root=tmp_path / "fixtures", work_dir=tmp_path)
    for file in ("manifest.json", "turns.jsonl"):
        assert (regenerated / file).read_bytes() == (committed / file).read_bytes(), (  # noqa: S101 pytest assertion
            f"{name}/{file} is stale: run `uv run python -m tests._seed_recordings {name}`"
        )
