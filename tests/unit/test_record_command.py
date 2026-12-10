"""`python -m agentic_cab record-scenario <name>` and `make record SCENARIO=<name>`.

The command wraps the default runtime (`build_model_runtimes(...).new()`) in a
`RecordingRuntime`, runs the scenario, checks its YAML invariants and saves the
recording. Here `build_model_runtimes` is patched to the fake Claude Code CLI, so
nothing reaches a model.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from agentic_cab import __main__ as cli
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.adapters.model_runtime.replay import ReplayFixtureMissing
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.composition import ModelRuntimes, build_replay_runtime
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.scenarios import runner
from tests._fake_claude_cli import FakeClaudeCli
from tests._scripted_brains import scenario_brain

_ROOT = Path(__file__).resolve().parents[2]
_RealAsyncClient = httpx.AsyncClient


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


async def _no_close() -> None:
    return None


def _fake_runtimes(scenario: str) -> Any:
    def _build(*_args: Any, **_kwargs: Any) -> ModelRuntimes:
        return ModelRuntimes(
            new=lambda: ClaudeAgentSdkRuntime(
                model=MODEL_ID,
                system_prompt=SYSTEM_PROMPT,
                transport_factory=FakeClaudeCli.factory(scenario_brain(scenario)),
            ),
            aclose=_no_close,
        )

    return _build


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(runner.httpx, "AsyncClient", _offline_client)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("AGENTIC_CAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENTIC_CAB_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(_ROOT)
    return tmp_path


def test_record_scenario_writes_a_replayable_recording(
    offline: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_model_runtimes", _fake_runtimes("01_happy_path"))
    fixtures = offline / "fixtures"

    result = CliRunner().invoke(
        cli.app, ["record-scenario", "01_happy_path", "--fixtures-root", str(fixtures)]
    )

    assert result.exit_code == 0, result.output  # noqa: S101 pytest assertion
    manifest = json.loads((fixtures / "01_happy_path" / "manifest.json").read_text())
    assert manifest["source"] == "recorded"  # noqa: S101 pytest assertion
    assert manifest["model"] == MODEL_ID  # noqa: S101 pytest assertion
    user_turns = yaml.safe_load((_ROOT / "scenarios" / "01_happy_path.yaml").read_text())[
        "user_turns"
    ]
    build_replay_runtime("01_happy_path", fixtures, user_turns=user_turns)


def test_runner_replays_from_a_fixtures_dir(offline: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync test: the CLI runs its own event loop (`asyncio.run`)."""
    monkeypatch.setattr(cli, "build_model_runtimes", _fake_runtimes("01_happy_path"))
    fixtures = offline / "fixtures"
    recorded = CliRunner().invoke(
        cli.app, ["record-scenario", "01_happy_path", "--fixtures-root", str(fixtures)]
    )
    assert recorded.exit_code == 0, recorded.output  # noqa: S101 pytest assertion
    session_id = asyncio.run(
        runner.run_scenario(
            _ROOT / "scenarios" / "01_happy_path.yaml",
            data_dir=offline / "replay-data",
            log_dir=offline / "replay-logs",
            replay_fixtures_dir=fixtures,
        )
    )
    assert (offline / "replay-logs" / f"{session_id}.jsonl").exists()  # noqa: S101 pytest assertion


async def test_runner_replay_fails_without_a_recording(offline: Path) -> None:
    with pytest.raises(ReplayFixtureMissing, match="make record SCENARIO=01_happy_path"):
        await runner.run_scenario(
            _ROOT / "scenarios" / "01_happy_path.yaml",
            data_dir=offline / "data",
            log_dir=offline / "logs",
            replay_fixtures_dir=offline / "empty",
        )


def test_record_scenario_refuses_to_save_when_invariants_fail(
    offline: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Scenario 03's brain never confirms a booking, so scenario 01's invariants fail.
    monkeypatch.setattr(cli, "build_model_runtimes", _fake_runtimes("03_bad_address"))
    fixtures = offline / "fixtures"

    result = CliRunner().invoke(
        cli.app, ["record-scenario", "01_happy_path", "--fixtures-root", str(fixtures)]
    )

    assert result.exit_code != 0  # noqa: S101 pytest assertion
    assert not (fixtures / "01_happy_path").exists()  # noqa: S101 pytest assertion


def test_record_scenario_without_a_name_is_a_usage_error() -> None:
    result = CliRunner().invoke(cli.app, ["record-scenario"])
    assert result.exit_code == 2  # noqa: S101 pytest assertion


def test_unknown_scenario_fails(offline: Path) -> None:
    result = CliRunner().invoke(cli.app, ["record-scenario", "99_nope"])
    assert result.exit_code == 1  # noqa: S101 pytest assertion
    assert "99_nope" in result.output  # noqa: S101 pytest assertion


def _recipe(target: str) -> str:
    lines = (_ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
    body: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        body.append(line.strip())
    return "\n".join(body)


def test_make_record_requires_scenario_and_runs_the_command() -> None:
    recipe = _recipe("record")
    assert 'test -n "$(SCENARIO)"' in recipe  # noqa: S101 pytest assertion
    assert "usage: make record SCENARIO=" in recipe  # noqa: S101 pytest assertion
    assert 'record-scenario "$(SCENARIO)"' in recipe  # noqa: S101 pytest assertion
