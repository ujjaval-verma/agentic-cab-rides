"""Offline twin of scenarios/08_policy_denies_over_cap.yaml (no LLM, no network).

It drives the production tool handlers over the scenario's own runtime, with a channel
that fails the test if it is asked, then checks the YAML's invariants on the action log.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.composition import build_scenario_runtime
from agentic_cab.core.ports import ConfirmationRequest, ConfirmationResult
from agentic_cab.scenarios.invariants import evaluate
from tests._fakes import seed_stops

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIO_PATH = _REPO_ROOT / "scenarios" / "08_policy_denies_over_cap.yaml"


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"offline test made a network call: {request.url}")


async def _no_prompt(request: ConfirmationRequest) -> ConfirmationResult:
    raise AssertionError(f"the gate was invoked: {request.summary}")


@pytest.mark.asyncio
async def test_08_ride_over_the_cap_is_denied_without_the_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scn: dict[str, Any] = yaml.safe_load(_SCENARIO_PATH.read_text())
    async with httpx.AsyncClient(transport=httpx.MockTransport(_no_network)) as http:
        rt = build_scenario_runtime(
            scn,
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=_REPO_ROOT / "fixtures" / "geocode",
            http=http,
        )
        monkeypatch.setattr(rt.channel, "request", _no_prompt)
        h = rt.handlers
        discovered = await h["discover_options"](seed_stops(rt.geocodes).model_dump())
        uberx = next(o for o in discovered["options"] if o["details"]["vehicle_class"] == "uberx")
        prepared = await h["prepare_booking"]({"option_id": uberx["option_id"]})
        result = await h["confirm_booking"]({"draft_id": prepared["draft_id"]})

    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "policy denied: over_ride_cap"  # noqa: S101 pytest assertion
    rows = rt.log.read(rt.session_id)
    failures = [(k, p) for k, passed, p in evaluate(rows, scn["invariants"]) if not passed]
    assert not failures, f"invariant failures: {failures}"  # noqa: S101 pytest assertion
