"""A failing cleanup step must not skip the runner's other cleanup.

`run_scenario` emits the meter tail in the same `finally` that closes its geocoder
http client. If that emit raises, the client must still close and the run's own
exception — not the logging failure — must reach the caller. If closing the http
client raises, the model runtimes the runner built must still close.

No real API call: `Anthropic` is a stub whose second model call raises.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from agentic_cab.composition import ModelRuntimes
from agentic_cab.core.audit_chain import verify_chain
from agentic_cab.scenarios.runner import run_scenario
from tests._model_fakes import api_runtimes
from tests.unit._cost_helpers import SessionCostFailingLog

_SCENARIO: dict[str, Any] = {
    "name": "unit_session_cost_failure",
    "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 1},
    "confirmation": {"channel": "scripted", "script": []},
    "user_turns": ["What's active?"],
}

_RUN_ERROR = "model unavailable mid-run"


def _list_active_response() -> MagicMock:
    """One read-only tool call, so the meter holds a call when the run fails."""
    block = MagicMock()
    block.type = "tool_use"
    block.name = "list_active_bookings"
    block.id = "tu_list"
    block.input = {}
    usage = MagicMock()
    usage.input_tokens = 100
    usage.output_tokens = 10
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    response = MagicMock()
    response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = usage
    return response


@pytest.mark.asyncio
async def test_failing_session_cost_emit_still_closes_client_and_keeps_run_error(
    tmp_path: Path,
) -> None:
    scenario_path = tmp_path / "unit_session_cost_failure.yaml"
    scenario_path.write_text(yaml.safe_dump(_SCENARIO))

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = [
        _list_active_response(),
        RuntimeError(_RUN_ERROR),
    ]
    http_client = MagicMock()
    http_client.aclose = AsyncMock()

    with (
        patch(
            "agentic_cab.scenarios.runner.build_model_runtimes",
            return_value=api_runtimes(stub_client),
        ),
        patch("agentic_cab.composition.JSONLActionLog", SessionCostFailingLog),
        patch("agentic_cab.scenarios.runner.httpx.AsyncClient", return_value=http_client),
        pytest.raises(RuntimeError, match=_RUN_ERROR),
    ):
        await run_scenario(scenario_path, data_dir=tmp_path / "data", log_dir=tmp_path / "logs")

    http_client.aclose.assert_awaited_once()

    (log_file,) = (tmp_path / "logs").glob("*.jsonl")
    lines = log_file.read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    assert rows[-1]["kind"] == "session_seal"  # noqa: S101 pytest assertion
    assert "session_cost" not in [r["kind"] for r in rows]  # noqa: S101 pytest assertion
    assert verify_chain(log_file.stem, lines).status == "ok"  # noqa: S101 pytest assertion


_CLOSE_ERROR = "geocoder client close failed"


@pytest.mark.asyncio
async def test_failing_http_client_close_still_closes_owned_model_runtimes(
    tmp_path: Path,
) -> None:
    scenario_path = tmp_path / "unit_http_close_failure.yaml"
    scenario_path.write_text(yaml.safe_dump({**_SCENARIO, "name": "unit_http_close_failure"}))

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = RuntimeError(_RUN_ERROR)
    built = api_runtimes(stub_client)
    runtimes_aclose = AsyncMock()
    owned = ModelRuntimes(new=built.new, aclose=runtimes_aclose)
    http_client = MagicMock()
    http_client.aclose = AsyncMock(side_effect=RuntimeError(_CLOSE_ERROR))

    with (
        patch("agentic_cab.scenarios.runner.build_model_runtimes", return_value=owned),
        patch("agentic_cab.scenarios.runner.httpx.AsyncClient", return_value=http_client),
        pytest.raises(RuntimeError),
    ):
        await run_scenario(scenario_path, data_dir=tmp_path / "data", log_dir=tmp_path / "logs")

    runtimes_aclose.assert_awaited_once()


class _RaisingSpyRuntime:
    """An injected runtime whose turn raises; counts `close()` calls."""

    def __init__(self) -> None:
        self.closed = 0

    async def run_turn(self, **_kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        raise RuntimeError(_RUN_ERROR)

    def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_a_raising_turn_still_closes_the_injected_runtime(tmp_path: Path) -> None:
    scenario_path = tmp_path / "unit_runtime_close.yaml"
    scenario_path.write_text(yaml.safe_dump({**_SCENARIO, "name": "unit_runtime_close"}))
    runtime = _RaisingSpyRuntime()
    http_client = MagicMock()
    http_client.aclose = AsyncMock()

    with (
        patch("agentic_cab.scenarios.runner.httpx.AsyncClient", return_value=http_client),
        pytest.raises(RuntimeError, match=_RUN_ERROR),
    ):
        await run_scenario(
            scenario_path,
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            model_runtime=runtime,
        )

    assert runtime.closed == 1  # noqa: S101 pytest assertion
