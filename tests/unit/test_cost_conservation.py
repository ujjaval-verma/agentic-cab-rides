"""Cost conservation: every recorded model call lands on exactly one action-log row.

A multi-turn scripted session — gated confirm, read-only tools, gated cancel, then a
read-only-only turn and a final text reply — must log every call `run_turn` records,
either on a gated `outcome` row or on the session-close `session_cost` row. Nothing is
dropped (the tail after the last gated drain used to be) and nothing is counted twice.

The expected total is hardcoded from the token table below, not re-derived from the
rows under test. No real API call is made: `Anthropic` is patched with a scripted stub.

CLAUDE.md invariants 6 (four-row contract untouched by the session row), 9 (FrozenClock
+ seeded RNG), 10 (integer money), 11 (ULID action ids).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.scenarios import invariants
from agentic_cab.scenarios.runner import run_scenario
from tests._model_fakes import api_runtimes
from tests.unit._cost_helpers import (
    discover_input,
    last_tool_result,
    seed_geocode_fixtures,
    tool_results,
)

_SCENARIO: dict[str, Any] = {
    "name": "unit_cost_conservation",
    "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
    "sim": {"rng_seed": 1},
    "confirmation": {
        "channel": "scripted",
        "script": [
            {"match": "Confirm", "action": "approve"},
            {"match": "Cancel", "action": "approve"},
        ],
    },
    "user_turns": [
        "Book me a ride from A to B.",
        "Where is it? Then cancel it.",
        "Anything still active?",
    ],
}

# Step i costs (i + 1) * 75_000 microcents:
#   cost = input * 500 + output * 2_500   (claude-opus-4-7, core/constants.py)
#
#   turn  step  tool                  input  output     cost   drained by
#   1     0     geocode_address         100      10    75_000  confirm
#   1     1     geocode_address         200      20   150_000  confirm
#   1     2     discover_options        300      30   225_000  confirm
#   1     3     prepare_booking         400      40   300_000  confirm
#   1     4     confirm_booking         500      50   375_000  confirm
#   1     5     (final text)            600      60   450_000  cancel
#   2     6     track_booking           700      70   525_000  cancel
#   2     7     list_active_bookings    800      80   600_000  cancel
#   2     8     cancel_booking          900      90   675_000  cancel
#   2     9     (final text)           1000     100   750_000  session_cost
#   3     10    list_active_bookings   1100     110   825_000  session_cost
#   3     11    (final text)           1200     120   900_000  session_cost
_USAGE_BY_STEP: list[tuple[int, int]] = [(100 * (i + 1), 10 * (i + 1)) for i in range(12)]

_EXPECTED_TOTAL_MICROCENTS = 5_850_000
_EXPECTED_CONFIRM_MICROCENTS = 1_125_000
_EXPECTED_CANCEL_MICROCENTS = 2_250_000
_EXPECTED_SESSION_COST_MICROCENTS = 2_475_000


def _booking_id(messages: list[dict[str, Any]]) -> str:
    """The booking_id confirm_booking returned, read back out of history."""
    return next(r["booking_id"] for r in tool_results(messages) if "booking_id" in r)


# Per step: a (tool, input-builder) pair, or None for a final text reply.
_Step = tuple[str, Callable[[list[dict[str, Any]]], dict[str, Any]]] | None
_STEPS: list[_Step] = [
    ("geocode_address", lambda _m: {"query": "A"}),
    ("geocode_address", lambda _m: {"query": "B"}),
    ("discover_options", discover_input),
    ("prepare_booking", lambda m: {"option_id": last_tool_result(m)["options"][0]["option_id"]}),
    ("confirm_booking", lambda m: {"draft_id": last_tool_result(m)["draft_id"]}),
    None,
    ("track_booking", lambda m: {"booking_id": _booking_id(m)}),
    ("list_active_bookings", lambda _m: {}),
    ("cancel_booking", lambda m: {"booking_id": _booking_id(m)}),
    None,
    ("list_active_bookings", lambda _m: {}),
    None,
]


def _usage(step: int) -> MagicMock:
    input_tokens, output_tokens = _USAGE_BY_STEP[step]
    usage = MagicMock()
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    return usage


def _response(step: int, messages: list[dict[str, Any]]) -> MagicMock:
    spec = _STEPS[step]
    block = MagicMock()
    response = MagicMock()
    if spec is None:
        block.type = "text"
        block.text = "Done."
        response.stop_reason = "end_turn"
    else:
        tool, build_input = spec
        block.type = "tool_use"
        block.name = tool
        block.id = f"tu_{step:03d}"
        block.input = build_input(messages)
        response.stop_reason = "tool_use"
    response.content = [block]
    response.usage = _usage(step)
    return response


def _scripted_client() -> MagicMock:
    step = 0

    def _create(**kwargs: Any) -> MagicMock:
        nonlocal step
        current = step
        step += 1
        return _response(current, kwargs["messages"])

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


async def _run(tmp_path: Path) -> list[dict[str, Any]]:
    scenario_path = tmp_path / "unit_cost_conservation.yaml"
    scenario_path.write_text(yaml.safe_dump(_SCENARIO))
    with patch(
        "agentic_cab.scenarios.runner.build_model_runtimes",
        return_value=api_runtimes(_scripted_client()),
    ):
        session_id = await run_scenario(
            scenario_path,
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=seed_geocode_fixtures(tmp_path / "geocode-fixtures"),
        )
    return JSONLActionLog(log_dir=tmp_path / "logs").read(session_id)


def _costed_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if "cost_microcents_since_last_action" in r]


@pytest.mark.asyncio
async def test_every_recorded_call_is_logged_exactly_once(tmp_path: Path) -> None:
    rows = await _run(tmp_path)

    gated_outcomes = [
        r
        for r in rows
        if r["kind"] == "outcome" and r["tool"] in {"confirm_booking", "cancel_booking"}
    ]
    session_rows = [r for r in rows if r["kind"] == "session_cost"]
    assert [r["status"] for r in gated_outcomes] == ["confirmed", "cancelled"]  # noqa: S101 pytest assertion
    assert len(session_rows) == 1  # noqa: S101 pytest assertion

    costs = [r["cost_microcents_since_last_action"] for r in [*gated_outcomes, *session_rows]]
    assert costs == [  # noqa: S101 pytest assertion
        _EXPECTED_CONFIRM_MICROCENTS,
        _EXPECTED_CANCEL_MICROCENTS,
        _EXPECTED_SESSION_COST_MICROCENTS,
    ]
    # Conservation: the hardcoded sum of every model call equals what the log reports.
    logged_total = sum(r["cost_microcents_since_last_action"] for r in _costed_rows(rows))
    assert logged_total == _EXPECTED_TOTAL_MICROCENTS  # noqa: S101 pytest assertion

    # No double counting: each call's token pair appears on exactly one row.
    logged_calls = [
        (c["input_tokens"], c["output_tokens"])
        for r in _costed_rows(rows)
        for c in r["llm_calls_since_last_action"]
    ]
    assert sorted(logged_calls) == sorted(_USAGE_BY_STEP)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_read_only_outcome_rows_carry_no_cost_fields(tmp_path: Path) -> None:
    rows = await _run(tmp_path)

    read_only = [
        r
        for r in rows
        if r["kind"] == "outcome" and r["tool"] in {"track_booking", "list_active_bookings"}
    ]
    assert len(read_only) == 3  # noqa: S101 pytest assertion
    for row in read_only:
        assert "cost_microcents_since_last_action" not in row  # noqa: S101 pytest assertion
        assert "llm_calls_since_last_action" not in row  # noqa: S101 pytest assertion


# One invariant spec per CHECKERS entry. `price_changed_rejected` asserts that a price
# change happened, which this session never has, so its expected verdict is False.
_INVARIANT_SPECS: list[tuple[dict[str, Any], bool]] = [
    ({"kind": "action_log_contains", "where": {"kind": "outcome", "status": "confirmed"}}, True),
    ({"kind": "four_row_pattern", "tool": "confirm_booking"}, True),
    ({"kind": "four_row_pattern", "tool": "cancel_booking"}, True),
    ({"kind": "no_double_booking"}, True),
    ({"kind": "fingerprint_verified_before_execute", "tool": "confirm_booking"}, True),
    ({"kind": "gate_invoked_for_tool", "tool": "confirm_booking"}, True),
    ({"kind": "gate_invoked_for_tool", "tool": "cancel_booking"}, True),
    ({"kind": "approval_evidence_present", "tool": "confirm_booking"}, True),
    ({"kind": "approval_evidence_present", "tool": "cancel_booking"}, True),
    ({"kind": "price_changed_rejected", "tool": "confirm_booking"}, False),
    ({"kind": "no_executed_after_price_changed", "tool": "confirm_booking"}, True),
    ({"kind": "provider_confirm_call_count", "tool": "confirm_booking", "count": 1}, True),
    ({"kind": "outcome_present", "tool": "cancel_booking", "status": "cancelled"}, True),
]


@pytest.mark.asyncio
async def test_session_cost_row_leaves_every_invariant_checker_verdict_unchanged(
    tmp_path: Path,
) -> None:
    """The session row is outside the four-row contract; no checker may trip on it."""
    rows = await _run(tmp_path)
    assert any(r["kind"] == "session_cost" for r in rows)  # noqa: S101 pytest assertion
    without_session_row = [r for r in rows if r["kind"] != "session_cost"]

    specs = [spec for spec, _ in _INVARIANT_SPECS]
    assert {s["kind"] for s in specs} == set(invariants.CHECKERS)  # noqa: S101 pytest assertion

    verdicts = [passed for _, passed, _ in invariants.evaluate(rows, specs)]
    baseline = [passed for _, passed, _ in invariants.evaluate(without_session_row, specs)]
    assert verdicts == [expected for _, expected in _INVARIANT_SPECS]  # noqa: S101 pytest assertion
    assert verdicts == baseline  # noqa: S101 pytest assertion
