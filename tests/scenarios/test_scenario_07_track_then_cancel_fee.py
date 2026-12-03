"""Offline twin of scenarios/07_track_then_cancel_fee.yaml (no LLM, no network).

The rendered transcript for 07 needs a live model; this test is the offline evidence.
It loads the same YAML, builds the production runtime with `build_scenario_runtime`,
and drives the production tool handlers turn by turn as a scripted agent, applying the
YAML's clock advance before each turn exactly as `run_scenario` does:

  turn 0: discover + prepare UberX     turn 2: (+90 s) track_booking
  turn 1: confirm_booking              turn 3: cancel_booking

Then it asserts the YAML's own invariants against the action log, and that the
scenario DB holds the `booking_events` row track wrote. Unmarked, so it runs in
`make test-fast`.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.composition import build_scenario_runtime
from agentic_cab.core.ids import new_turn_id
from agentic_cab.scenarios.invariants import evaluate
from agentic_cab.scenarios.runner import turn_advance
from tests._fakes import seed_stops

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIO_PATH = _REPO_ROOT / "scenarios" / "07_track_then_cancel_fee.yaml"
_GEOCODE_FIXTURES = _REPO_ROOT / "fixtures" / "geocode"


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


@pytest.mark.asyncio
async def test_07_track_then_cancel_charges_fee_offline(tmp_path: Path) -> None:
    scn: dict[str, Any] = yaml.safe_load(_SCENARIO_PATH.read_text())
    data_dir = tmp_path / "data"
    async with httpx.AsyncClient(transport=httpx.MockTransport(_no_network)) as http:
        rt = build_scenario_runtime(
            scn,
            data_dir=data_dir,
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=_GEOCODE_FIXTURES,
            http=http,
        )
        assert isinstance(rt.clock, FrozenClock)  # noqa: S101 pytest assertion
        clock = rt.clock
        h = rt.handlers
        state: dict[str, str] = {}

        async def book() -> None:
            discovered = await h["discover_options"](seed_stops(rt.geocodes).model_dump())
            uberx = next(
                o for o in discovered["options"] if o["details"]["vehicle_class"] == "uberx"
            )
            prepared = await h["prepare_booking"]({"option_id": uberx["option_id"]})
            state["draft_id"] = prepared["draft_id"]

        async def confirm() -> None:
            confirmed = await h["confirm_booking"]({"draft_id": state["draft_id"]})
            assert confirmed["status"] == "confirmed", confirmed  # noqa: S101 pytest assertion
            state["booking_id"] = confirmed["booking_id"]

        async def track() -> None:
            tracked = await h["track_booking"]({"booking_id": state["booking_id"]})
            assert tracked["status"] == "driver_arriving", tracked  # noqa: S101 pytest assertion

        async def cancel() -> None:
            cancelled = await h["cancel_booking"]({"booking_id": state["booking_id"]})
            assert cancelled["status"] == "cancelled", cancelled  # noqa: S101 pytest assertion

        turns = [book, confirm, track, cancel]
        assert len(turns) == len(scn["user_turns"])  # noqa: S101 pytest assertion
        for i, turn in enumerate(turns):
            clock.tick(turn_advance(scn, i))
            rt.turn_id_ref[0] = new_turn_id()
            await turn()

    rows = rt.log.read(rt.session_id)
    failures = [(k, p) for k, passed, p in evaluate(rows, scn["invariants"]) if not passed]
    assert not failures, f"invariant failures: {failures}"  # noqa: S101 pytest assertion

    conn = sqlite3.connect(data_dir / f"{scn['name']}.db")
    try:
        events = conn.execute(
            "SELECT kind, payload FROM booking_events WHERE booking_id = ? ORDER BY id",
            (state["booking_id"],),
        ).fetchall()
    finally:
        conn.close()
    assert events, "track must have written a booking_events row"  # noqa: S101 pytest assertion
    kind, payload = events[-1]
    assert kind == "status_changed"  # noqa: S101 pytest assertion
    assert json.loads(payload)["to"] == "driver_arriving"  # noqa: S101 pytest assertion
