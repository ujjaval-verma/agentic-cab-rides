"""`RecordingRuntime` records a run at the port boundary; `ReplayRuntime` plays it back.

Each scenario is recorded on `ClaudeAgentSdkRuntime` over the fake Claude Code CLI
(driven by the scenario's scripted brain), then replayed with no model at all. The
two action logs must be equal once per-run ids are stripped. The recording holds no
SDK session id, message id or tool-use id, and a recorded approval never stands in
for the channel: replayed against a declining script, the gate declines.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.adapters.model_runtime.recording import RecordingRejected, RecordingRuntime
from agentic_cab.adapters.model_runtime.replay import ReplayMismatch, ReplayRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.scenarios import runner
from agentic_cab.tools.catalog import tool_defs
from tests._action_log_normalize import normalize_log
from tests._fake_claude_cli import FakeClaudeCli
from tests._scripted_brains import SCENARIO_NAMES, scenario_brain

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIOS = _REPO_ROOT / "scenarios"
# Hash-chain fields hash the per-run ids, so they differ run to run.
_CHAIN_KEYS = ("prev_hash", "row_hash", "final_hash")
_RealAsyncClient = httpx.AsyncClient


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(runner.httpx, "AsyncClient", _offline_client)
    # The SDK runtime's close deletes Claude Code transcripts: never `~/.claude`.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


def _no_hits(_text: str) -> list[str]:
    return []


def _recorder(scenario: str, scan: Any = _no_hits) -> RecordingRuntime:
    inner = ClaudeAgentSdkRuntime(
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        transport_factory=FakeClaudeCli.factory(scenario_brain(scenario)),
    )
    return RecordingRuntime(
        inner,
        scenario=scenario,
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        scan=scan,
        source="scripted-seed",
    )


def _replayer(directory: Path, scenario_path: Path) -> ReplayRuntime:
    return ReplayRuntime(
        directory,
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        tools=tool_defs(),
        user_turns=yaml.safe_load(scenario_path.read_text())["user_turns"],
    )


async def _run(
    scenario_path: Path, runtime: ModelRuntime, tmp_path: Path, label: str
) -> list[dict[str, Any]]:
    log_dir = tmp_path / label / "logs"
    session_id = await runner.run_scenario(
        scenario_path, data_dir=tmp_path / label / "data", log_dir=log_dir, model_runtime=runtime
    )
    text = (log_dir / f"{session_id}.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _comparable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = normalize_log(rows)
    for row in out:
        for key in _CHAIN_KEYS:
            row.pop(key, None)
    return out


async def _record(scenario: str, tmp_path: Path) -> tuple[Path, list[dict[str, Any]]]:
    recorder = _recorder(scenario)
    rows = await _run(_SCENARIOS / f"{scenario}.yaml", recorder, tmp_path, "record")
    directory = tmp_path / "fixtures" / scenario
    recorder.save(directory)
    return directory, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIO_NAMES)
async def test_replay_reproduces_the_recorded_action_log(scenario: str, tmp_path: Path) -> None:
    directory, recorded = await _record(scenario, tmp_path)
    scenario_path = _SCENARIOS / f"{scenario}.yaml"
    replayer = _replayer(directory, scenario_path)
    replayed = await _run(scenario_path, replayer, tmp_path, "replay")
    replayer.assert_exhausted()

    assert [r.get("kind") for r in replayed] == [r.get("kind") for r in recorded]  # noqa: S101 pytest assertion
    for i, (a, b) in enumerate(zip(_comparable(recorded), _comparable(replayed), strict=True)):
        assert a == b, f"row {i} differs:\n  recorded: {a}\n  replayed: {b}"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_recording_holds_no_sdk_session_message_or_tool_use_id(tmp_path: Path) -> None:
    directory, _ = await _record("05_cancellation", tmp_path)
    text = (directory / "manifest.json").read_text() + (directory / "turns.jsonl").read_text()
    for marker in ("session", "msg_", "toolu_", "mcp__", "claude-config"):
        assert marker not in text, marker  # noqa: S101 pytest assertion
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["source"] == "scripted-seed"  # noqa: S101 pytest assertion
    assert manifest["turns"] == 3  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_save_refuses_when_the_scan_matches(tmp_path: Path) -> None:
    def _flag(text: str) -> list[str]:
        return ["email"] if "Book" in text else []

    recorder = _recorder("01_happy_path", scan=_flag)
    await _run(_SCENARIOS / "01_happy_path.yaml", recorder, tmp_path, "record")
    directory = tmp_path / "fixtures" / "01_happy_path"
    with pytest.raises(RecordingRejected, match="email"):
        recorder.save(directory)
    assert not directory.exists()  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_recorded_approval_never_stands_in_for_a_declining_channel(tmp_path: Path) -> None:
    """Invariant 2: the replayed confirm_booking reaches the channel, which declines; the
    outcome is rejected, nothing executes, and replay fails on the drifted result."""
    directory, _ = await _record("01_happy_path", tmp_path)
    scn = yaml.safe_load((_SCENARIOS / "01_happy_path.yaml").read_text())
    for rule in scn["confirmation"]["script"]:
        rule["action"] = "decline"
    declining = tmp_path / "01_happy_path.yaml"
    declining.write_text(yaml.safe_dump(scn))

    log_dir = tmp_path / "replay" / "logs"
    with pytest.raises(ReplayMismatch, match=r"tool result drift.*confirm_booking"):
        await runner.run_scenario(
            declining,
            data_dir=tmp_path / "replay" / "data",
            log_dir=log_dir,
            model_runtime=_replayer(directory, declining),
        )

    (log_file,) = log_dir.glob("*.jsonl")
    rows = [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]
    confirm = [r for r in rows if r.get("tool") == "confirm_booking"]
    assert [r["kind"] for r in confirm] == ["requested", "verified", "outcome"]  # noqa: S101 pytest assertion
    assert confirm[1]["result"] == "rejected"  # noqa: S101 pytest assertion
    assert confirm[1]["checks"]["confirmation"]["approved"] is False  # noqa: S101 pytest assertion
    assert confirm[2]["status"] == "rejected"  # noqa: S101 pytest assertion
