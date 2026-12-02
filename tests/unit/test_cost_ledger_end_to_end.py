"""End-to-end join of the P8 cost ledger: what `run_turn` records is what a gated
`outcome` row reports.

Everything else in the P8 suite tests one half. `test_agent_loop_cost.py` asserts on a
fake meter's internal list (producer side); `test_cost_ledger.py` hand-records calls
straight onto an `InMemoryCostMeter` (consumer side). Neither notices a wiring site that
hands the gated tools a *second* meter — the ledger then looks populated and reports
`[]` / `0` forever, silently.

This test runs the whole path with a stubbed Anthropic client of known token usage:
run_turn → meter.record → gated tool → meter.drain → emitted outcome row, and asserts a
hardcoded microcent total (not a re-derivation from the row under test). The call made
after the last gated drain (the final text reply) is asserted on the `session_cost` row
the scenario runner emits at scenario end.

No real API call is ever made: `Anthropic` is patched with a scripted stub that reads
the loop's own tool_result history to supply the ids it could not know in advance.

CLAUDE.md invariants 6 (action-log shape), 9 (FrozenClock + seeded RNG), 10 (integer
money).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.core.types import AddressRef
from agentic_cab.scenarios.runner import run_scenario

_SCENARIO: dict[str, Any] = {
    "name": "unit_cost_ledger_e2e",
    "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 1},
    "confirmation": {
        "channel": "scripted",
        "script": [
            {"match": "Confirm", "action": "approve"},
            {"match": "Cancel", "action": "approve"},
        ],
    },
    "user_turns": ["Book me a ride, then cancel it."],
}

# Token counts per model call, in the order the scripted agent makes them. Each step
# has a distinct cost so a drain of the wrong calls cannot coincidentally match.
#
#   cost_microcents = input * 500 + output * 2_500   (claude-opus-4-7, core/constants.py)
#
#   step  tool                input  output   cost
#   0     geocode_address       100      10     75_000
#   1     geocode_address       200      20    150_000
#   2     discover_options      300      30    225_000
#   3     prepare_booking       400      40    300_000
#   4     confirm_booking       500      50    375_000
#   5     cancel_booking        600      60    450_000
#   6     (final text)          700      70    525_000   (session_cost at scenario end)
_USAGE_BY_STEP: list[tuple[int, int]] = [
    (100, 10),
    (200, 20),
    (300, 30),
    (400, 40),
    (500, 50),
    (600, 60),
    (700, 70),
]

# confirm_booking drains steps 0-4 (the calls that preceded its handler).
_EXPECTED_CONFIRM_MICROCENTS = 1_125_000
# cancel_booking drains step 5 only — the first drain emptied the buffer.
_EXPECTED_CANCEL_MICROCENTS = 450_000
# The final text reply (step 6) follows the last gated drain; scenario end records it.
_EXPECTED_SESSION_COST_MICROCENTS = 525_000


def _usage(step: int) -> MagicMock:
    """A usage stub with real ints — run_turn builds a StrictInt LLMCall from these."""
    input_tokens, output_tokens = _USAGE_BY_STEP[step]
    usage = MagicMock()
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    return usage


def _tool_use_response(step: int, tool_name: str, tool_input: dict[str, Any]) -> MagicMock:
    block = MagicMock()
    block.type = "tool_use"
    block.name = tool_name
    block.id = f"tu_{step:03d}"
    block.input = tool_input

    response = MagicMock()
    response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = _usage(step)
    return response


def _end_turn_response(step: int) -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = "Booked and cancelled."

    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [block]
    response.usage = _usage(step)
    return response


def _tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool_result payload the agent loop appended to history, oldest first.

    The scripted agent cannot hardcode `geocode_id` / `option_id` / `draft_id` /
    `booking_id` — they are minted at runtime — so it reads them back out of the
    conversation, exactly as a real model would.
    """
    results: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results.append(json.loads(block["content"]))
    return results


def _last_tool_result(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the most recent tool_result payload the agent loop appended to history."""
    results = _tool_results(messages)
    if not results:
        msg = "scripted agent expected a tool_result in history and found none"
        raise AssertionError(msg)
    return results[-1]


def _discover_input(messages: list[dict[str, Any]]) -> dict[str, Any]:
    pickup, dropoff = (r["geocode_id"] for r in _tool_results(messages))
    return {"pickup_geocode_id": pickup, "dropoff_geocode_id": dropoff}


# One (tool, input-builder) per tool-calling step; the step after the last is end_turn.
_STEPS: list[tuple[str, Callable[[list[dict[str, Any]]], dict[str, Any]]]] = [
    ("geocode_address", lambda _m: {"query": "A"}),
    ("geocode_address", lambda _m: {"query": "B"}),
    ("discover_options", _discover_input),
    ("prepare_booking", lambda m: {"option_id": _last_tool_result(m)["options"][0]["option_id"]}),
    ("confirm_booking", lambda m: {"draft_id": _last_tool_result(m)["draft_id"]}),
    ("cancel_booking", lambda m: {"booking_id": _last_tool_result(m)["booking_id"]}),
]


def _scripted_client() -> MagicMock:
    """A stub Anthropic client that books then cancels a ride, in seven model calls."""
    step = 0

    def _create(**kwargs: Any) -> MagicMock:
        nonlocal step
        current = step
        step += 1
        if current >= len(_STEPS):
            return _end_turn_response(current)
        tool, build_input = _STEPS[current]
        return _tool_use_response(current, tool, build_input(kwargs["messages"]))

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


def _seed_geocode_fixtures(fixtures_dir: Path) -> Path:
    """Seed the "A"/"B" stops the scripted agent geocodes, keeping the run offline."""
    cache = GeocodeCache(cache_dir=fixtures_dir)
    for query, formatted, lat, lng in (
        ("A", "Stop A, Testville", 37.7749, -122.4194),
        ("B", "Stop B, Testville", 37.7849, -122.4094),
    ):
        cache.put(
            query,
            AddressRef(
                raw=query,
                formatted=formatted,
                lat=lat,
                lng=lng,
                confidence=0.95,
                provider_metadata={"alternates": []},
            ),
        )
    return fixtures_dir


def _outcome_row(rows: list[dict[str, Any]], tool: str) -> dict[str, Any]:
    matches = [r for r in rows if r["kind"] == "outcome" and r.get("tool") == tool]
    assert len(matches) == 1, f"expected exactly one {tool} outcome row, got {len(matches)}"  # noqa: S101 pytest assertion
    return matches[0]


@pytest.mark.asyncio
async def test_cost_recorded_by_run_turn_lands_on_the_gated_outcome_rows(tmp_path: Path) -> None:
    """A cost the agent loop records must reach the gated tool's emitted outcome row.

    This is the producer→consumer join. If any wiring site hands the gated tools a
    second CostMeter, both totals below collapse to 0 while every other test in the
    suite stays green.
    """
    scenario_path = tmp_path / "unit_cost_ledger_e2e.yaml"
    scenario_path.write_text(yaml.safe_dump(_SCENARIO))

    with patch("agentic_cab.scenarios.runner.Anthropic", return_value=_scripted_client()):
        session_id = await run_scenario(
            scenario_path,
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=_seed_geocode_fixtures(tmp_path / "geocode-fixtures"),
        )

    rows = JSONLActionLog(log_dir=tmp_path / "logs").read(session_id)

    confirm_outcome = _outcome_row(rows, "confirm_booking")
    assert confirm_outcome["status"] == "confirmed"  # noqa: S101 pytest assertion
    assert confirm_outcome["cost_microcents_since_last_action"] == _EXPECTED_CONFIRM_MICROCENTS  # noqa: S101 pytest assertion
    confirm_calls = confirm_outcome["llm_calls_since_last_action"]
    assert len(confirm_calls) == 5  # noqa: S101 pytest assertion
    assert [c["input_tokens"] for c in confirm_calls] == [100, 200, 300, 400, 500]  # noqa: S101 pytest assertion
    assert [c["output_tokens"] for c in confirm_calls] == [10, 20, 30, 40, 50]  # noqa: S101 pytest assertion
    assert all("latency_ms" not in c for c in confirm_calls)  # noqa: S101 pytest assertion

    cancel_outcome = _outcome_row(rows, "cancel_booking")
    assert cancel_outcome["status"] == "cancelled"  # noqa: S101 pytest assertion
    assert cancel_outcome["cost_microcents_since_last_action"] == _EXPECTED_CANCEL_MICROCENTS  # noqa: S101 pytest assertion
    cancel_calls = cancel_outcome["llm_calls_since_last_action"]
    assert len(cancel_calls) == 1  # noqa: S101 pytest assertion
    assert cancel_calls[0]["input_tokens"] == 600  # noqa: S101 pytest assertion
    assert cancel_calls[0]["output_tokens"] == 60  # noqa: S101 pytest assertion
    assert "latency_ms" not in cancel_calls[0]  # noqa: S101 pytest assertion

    session_rows = [r for r in rows if r["kind"] == "session_cost"]
    assert len(session_rows) == 1, "the final reply must reach a session_cost row"  # noqa: S101 pytest assertion
    session_row = session_rows[0]
    assert session_row["reason"] == "scenario_end"  # noqa: S101 pytest assertion
    assert session_row["cost_microcents_since_last_action"] == _EXPECTED_SESSION_COST_MICROCENTS  # noqa: S101 pytest assertion
    tail_calls = session_row["llm_calls_since_last_action"]
    assert [(c["input_tokens"], c["output_tokens"]) for c in tail_calls] == [(700, 70)]  # noqa: S101 pytest assertion
    assert session_row["action_id"] not in {  # noqa: S101 pytest assertion
        r["action_id"] for r in rows if r["kind"] != "session_cost"
    }
