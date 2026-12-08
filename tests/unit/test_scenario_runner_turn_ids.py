"""The scenario runner mints a fresh ULID turn_id for every user turn (invariant 11).

Two user turns, each making one read-only `list_active_bookings` call through a
stubbed Anthropic client: the two `requested` rows must carry different, valid
ULID turn_ids, and the session-close `session_cost` row must still be emitted.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.core.audit_chain import verify_chain
from agentic_cab.core.ids import SESSION_ID_PATTERN
from agentic_cab.scenarios.runner import run_scenario
from tests._model_fakes import api_runtimes

_SCENARIO: dict[str, Any] = {
    "name": "unit_turn_ids",
    "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 3},
    "confirmation": {"channel": "scripted", "script": []},
    "user_turns": ["What's active?", "And now?"],
}


def _usage() -> MagicMock:
    usage = MagicMock()
    usage.input_tokens = 100
    usage.output_tokens = 10
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    return usage


def _list_active_response(step: int) -> MagicMock:
    block = MagicMock()
    block.type = "tool_use"
    block.name = "list_active_bookings"
    block.id = f"tu_list_{step}"
    block.input = {}
    response = MagicMock()
    response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = _usage()
    return response


def _end_turn_response() -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = "Nothing active."
    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [block]
    response.usage = _usage()
    return response


@pytest.mark.asyncio
async def test_each_user_turn_gets_its_own_turn_id(tmp_path: Path) -> None:
    scenario_path = tmp_path / "unit_turn_ids.yaml"
    scenario_path.write_text(yaml.safe_dump(_SCENARIO))

    stub_client = MagicMock()
    stub_client.messages.create.side_effect = [
        _list_active_response(1),
        _end_turn_response(),
        _list_active_response(2),
        _end_turn_response(),
    ]

    with patch(
        "agentic_cab.scenarios.runner.build_model_runtimes", return_value=api_runtimes(stub_client)
    ):
        session_id = await run_scenario(
            scenario_path, data_dir=tmp_path / "data", log_dir=tmp_path / "logs"
        )

    rows = JSONLActionLog(log_dir=tmp_path / "logs").read(session_id)
    turn_ids = [r["turn_id"] for r in rows if r["kind"] == "requested"]
    assert len(turn_ids) == 2  # noqa: S101 pytest assertion
    assert turn_ids[0] != turn_ids[1]  # noqa: S101 pytest assertion
    assert all(re.fullmatch(SESSION_ID_PATTERN, t) for t in turn_ids)  # noqa: S101 pytest assertion
    session_cost = [r for r in rows if r["kind"] == "session_cost"]
    assert [r["reason"] for r in session_cost] == ["scenario_end"]  # noqa: S101 pytest assertion
    assert rows[-1]["kind"] == "session_seal"  # noqa: S101 pytest assertion
    assert rows[-1]["reason"] == "scenario_end"  # noqa: S101 pytest assertion
    lines = (tmp_path / "logs" / f"{session_id}.jsonl").read_text().splitlines()
    assert verify_chain(session_id, lines).status == "ok"  # noqa: S101 pytest assertion
