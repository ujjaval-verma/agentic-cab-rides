"""Every scenario's gate, fingerprint, re-quote and idempotency behave alike on both runtimes.

Each scenario under `scenarios/` runs through the real `run_scenario` twice, driven
by the same scripted brain (`tests/_scripted_brains.py`):

- `api`: `AnthropicApiRuntime` over `FakeAsyncAnthropic`, built by composition;
- `sdk`: `ClaudeAgentSdkRuntime` over `FakeClaudeCli`, a fake Claude Code CLI, so
  the tools go through the real `create_sdk_mcp_server` path.

Both runs must pass the scenario's own YAML invariants, and their action logs must
be equal once per-run ids are stripped (and the meter's `provider` and
`cost_basis`, which name the runtime and how it is billed). No network (the runner's HTTP
client refuses every request, so geocoding comes only from `fixtures/geocode`), no API key,
no Claude Code login.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.scenarios import runner
from agentic_cab.scenarios.invariants import evaluate
from tests._action_log_normalize import normalize_log
from tests._fake_claude_cli import FakeClaudeCli
from tests._model_fakes import FakeAsyncAnthropic, api_runtimes
from tests._scripted_brains import SCENARIO_NAMES, scenario_brain

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIOS = _REPO_ROOT / "scenarios"
_RUNTIMES = ("api", "sdk")
# Hash-chain fields hash the per-run ids, so they differ run to run.
_CHAIN_KEYS = ("prev_hash", "row_hash", "final_hash")

_RealAsyncClient = httpx.AsyncClient


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


def _runtime(kind: str, scenario: str) -> ModelRuntime:
    brain = scenario_brain(scenario)
    if kind == "api":
        runtime: ModelRuntime = api_runtimes(FakeAsyncAnthropic(brain)).new()
        return runtime
    return ClaudeAgentSdkRuntime(
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        transport_factory=FakeClaudeCli.factory(brain),
    )


async def _run(
    kind: str, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    monkeypatch.setattr(runner.httpx, "AsyncClient", _offline_client)
    # The runner closes the runtime, and the SDK runtime's close deletes Claude Code
    # transcripts: point it at a throwaway config dir, never `~/.claude`.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    log_dir = tmp_path / kind / "logs"
    session_id = await runner.run_scenario(
        _SCENARIOS / f"{scenario}.yaml",
        data_dir=tmp_path / kind / "data",
        log_dir=log_dir,
        model_runtime=_runtime(kind, scenario),
    )
    text = (log_dir / f"{session_id}.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _comparable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = normalize_log(rows)
    for row in out:
        for key in _CHAIN_KEYS:
            row.pop(key, None)
        for llm_call in row.get("llm_calls_since_last_action") or []:
            llm_call.pop("provider", None)
            llm_call.pop("cost_basis", None)
    return out


def _failures(rows: list[dict[str, Any]], scenario: str) -> list[tuple[str, dict[str, Any]]]:
    spec = yaml.safe_load((_SCENARIOS / f"{scenario}.yaml").read_text())
    return [(kind, params) for kind, ok, params in evaluate(rows, spec["invariants"]) if not ok]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIO_NAMES)
@pytest.mark.parametrize("kind", _RUNTIMES)
async def test_scenario_invariants_hold_on_runtime(
    kind: str, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = _failures(await _run(kind, scenario, tmp_path, monkeypatch), scenario)
    assert not failures, f"invariant failures: {failures}"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIO_NAMES)
async def test_action_logs_match_across_runtimes(
    scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _comparable(await _run("api", scenario, tmp_path, monkeypatch))
    sdk = _comparable(await _run("sdk", scenario, tmp_path, monkeypatch))
    assert [r.get("kind") for r in api] == [r.get("kind") for r in sdk]  # noqa: S101 pytest assertion
    for i, (a, s) in enumerate(zip(api, sdk, strict=True)):
        assert a == s, f"row {i} differs:\n  api: {a}\n  sdk: {s}"  # noqa: S101 pytest assertion


def test_every_scenario_yaml_is_covered() -> None:
    on_disk = sorted(p.stem for p in _SCENARIOS.glob("*.yaml"))
    assert list(SCENARIO_NAMES) == on_disk  # noqa: S101 pytest assertion
    assert "06_cross_session_dedup" in SCENARIO_NAMES  # noqa: S101 pytest assertion
