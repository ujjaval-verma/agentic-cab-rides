"""Regenerate the scripted seed recordings under `fixtures/model/`.

A seed goes through the real recording path (`scenarios.runner.record_scenario`,
the code behind `make record`), but the model is the scenario's scripted brain
(`tests/_scripted_brains.py`) played by the fake Claude Code CLI
(`tests/_fake_claude_cli.py`) on the real `ClaudeAgentSdkRuntime`. So no model is
called and the output is deterministic; each seed is marked
`source: scripted-seed`. A live recording (`make record SCENARIO=<name>`) replaces
a seed (docs/MODEL_REPLAY.md).

    uv run python -m tests._seed_recordings            # every scenario
    uv run python -m tests._seed_recordings 05_cancellation
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.composition import MODEL_FIXTURES_DIR, ModelRuntimes
from agentic_cab.core.constants import MODEL_ID
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.scenarios import runner
from tests._fake_claude_cli import FakeClaudeCli
from tests._scripted_brains import SCENARIO_NAMES, scenario_brain

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCENARIOS = _REPO_ROOT / "scenarios"
_RealAsyncClient = httpx.AsyncClient


async def _no_close() -> None:
    return None


def seed_runtimes(scenario: str) -> ModelRuntimes:
    """`ModelRuntimes` whose runtime is the SDK runtime over the fake CLI and `scenario`'s brain."""

    def _new() -> ModelRuntime:
        return ClaudeAgentSdkRuntime(
            model=MODEL_ID,
            system_prompt=SYSTEM_PROMPT,
            transport_factory=FakeClaudeCli.factory(scenario_brain(scenario)),
        )

    return ModelRuntimes(new=_new, aclose=_no_close)


def _no_network(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(f"seed recording made a network call: {request.url}")


def _offline_client() -> httpx.AsyncClient:
    return _RealAsyncClient(transport=httpx.MockTransport(_no_network))


@contextmanager
def _isolated(work_dir: Path) -> Iterator[None]:
    """No network (geocoding comes only from fixtures/geocode), and the SDK
    runtime's transcript cleanup pointed at `work_dir`, never the user's config."""
    saved_client = runner.httpx.AsyncClient
    saved_config = os.environ.get("CLAUDE_CONFIG_DIR")
    runner.httpx.AsyncClient = _offline_client  # type: ignore[misc]
    os.environ["CLAUDE_CONFIG_DIR"] = str(work_dir / "claude-config")
    try:
        yield
    finally:
        runner.httpx.AsyncClient = saved_client  # type: ignore[misc]
        if saved_config is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = saved_config


async def write_seed(scenario: str, *, fixtures_root: Path, work_dir: Path) -> Path:
    """Record `scenario`'s scripted seed into `fixtures_root/<scenario>/`; returns that dir."""
    with _isolated(work_dir):
        return await runner.record_scenario(
            _SCENARIOS / f"{scenario}.yaml",
            fixtures_root=fixtures_root,
            data_dir=work_dir / "data",
            log_dir=work_dir / "logs",
            runtimes=seed_runtimes(scenario),
            source="scripted-seed",
        )


async def _main(names: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        for name in names:
            directory = await write_seed(
                name, fixtures_root=MODEL_FIXTURES_DIR, work_dir=Path(tmp) / name
            )
            print(f"seeded {directory.relative_to(_REPO_ROOT)}")  # noqa: T201 CLI output


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1:] or list(SCENARIO_NAMES)))
