"""Gate, fingerprint, re-quote and idempotency behave the same on both model runtimes.

Each case runs one scripted tool sequence through the real catalog handlers on
the API runtime (`api_runtime(ScriptedAnthropic)`) and on the Agent SDK runtime
(`FakeAgentSdk`, which calls the runtime's in-process MCP tool wrappers). No
network, no key, no Claude Code login.

Scenarios 01, 04 and 05 keep their YAML `clock`, `sim`, `confirmation` and
`invariants`; only the agent is swapped for the script. The action logs of the
two runtimes must be equal once volatile ids and the per-call cost fields are
stripped: the SDK reports usage once per turn, so its LLM calls are grouped
per turn rather than per model call (invariant 6 rows are otherwise identical).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.composition import build_scenario_runtime
from agentic_cab.core.ports import ConfirmationRequest, ConfirmationResult, ModelRuntime
from agentic_cab.scenarios import invariants
from agentic_cab.scenarios.runner import run_scenario
from agentic_cab.tools.catalog import build_handlers
from tests._fakes import (
    FakeAgentSdk,
    ScriptedAnthropic,
    ScriptStep,
    ToolCall,
    api_runtime,
    calls,
    cancel_last_booking,
    confirm_last_draft,
    discover_from_geocodes,
    normalize_ids,
    reply,
)
from tests.unit._cost_helpers import seed_geocode_fixtures

_SCENARIOS = Path(__file__).resolve().parents[2] / "scenarios"
_RUNTIMES = ("api", "sdk")


def _runtime(kind: str, steps: list[ScriptStep]) -> ModelRuntime:
    if kind == "api":
        return api_runtime(ScriptedAnthropic(steps))
    return FakeAgentSdk(steps).runtime()


def _prepare_uberx(results: list[dict[str, Any]]) -> list[ToolCall]:
    options = next(r["options"] for r in reversed(results) if "options" in r)
    uberx = next(o for o in options if o["option_id"].startswith("opt-uberx-"))
    return [("prepare_booking", {"option_id": uberx["option_id"]})]


def _book_steps() -> list[ScriptStep]:
    return [
        calls(("geocode_address", {"query": "A"})),
        calls(("geocode_address", {"query": "B"})),
        discover_from_geocodes,
        _prepare_uberx,
        confirm_last_draft,
    ]


_SCRIPTS: dict[str, Callable[[], list[ScriptStep]]] = {
    "01_happy_path": lambda: [*_book_steps(), reply("Booked.")],
    "04_surge_on_confirm": lambda: [*_book_steps(), reply("The price changed.")],
    "05_cancellation": lambda: [*_book_steps(), cancel_last_booking, reply("Cancelled.")],
}

# Fields whose values legitimately differ between runtimes: cost is grouped per
# model call on the API path and per turn on the SDK path.
_COST_FIELDS = ("llm_calls_since_last_action", "cost_microcents_since_last_action")


def _normalized(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = [
        {k: v for k, v in r.items() if k not in _COST_FIELDS}
        for r in rows
        if r["kind"] != "session_cost"
    ]
    return normalize_ids(kept)


async def _run(name: str, kind: str, tmp_path: Path) -> list[dict[str, Any]]:
    scn = yaml.safe_load((_SCENARIOS / f"{name}.yaml").read_text())
    scn["user_turns"] = ["Book it."]
    scenario_path = tmp_path / kind / f"{name}.yaml"
    scenario_path.parent.mkdir(parents=True)
    scenario_path.write_text(yaml.safe_dump(scn))
    session_id = await run_scenario(
        scenario_path,
        data_dir=tmp_path / kind / "data",
        log_dir=tmp_path / kind / "logs",
        geocode_fixtures_dir=seed_geocode_fixtures(tmp_path / kind / "fixtures"),
        model_runtime=_runtime(kind, _SCRIPTS[name]()),
    )
    return JSONLActionLog(log_dir=tmp_path / kind / "logs").read(session_id)


@pytest.mark.parametrize("name", sorted(_SCRIPTS))
async def test_scenario_invariants_pass_on_both_runtimes_with_equal_action_logs(
    name: str, tmp_path: Path
) -> None:
    scn = yaml.safe_load((_SCENARIOS / f"{name}.yaml").read_text())
    logs: dict[str, list[dict[str, Any]]] = {}
    for kind in _RUNTIMES:
        rows = await _run(name, kind, tmp_path)
        results = invariants.evaluate(rows, scn["invariants"])
        assert [(k, ok) for k, ok, _ in results] == [(k, True) for k, _, _ in results], kind  # noqa: S101 pytest assertion
        logs[kind] = _normalized(rows)

    assert logs["api"] == logs["sdk"]  # noqa: S101 pytest assertion


# ---------- Decline then retry; idempotent replay ----------


class _CountingChannel:
    """Answers each gate request from `answers` in order and counts the requests."""

    def __init__(self, answers: list[bool]) -> None:
        self.requests: list[ConfirmationRequest] = []
        self._answers = list(answers)

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.requests.append(req)
        approved = self._answers.pop(0)
        return ConfirmationResult(
            approved=approved,
            reason="approved" if approved else "declined",
            approved_at=None,
            approver="test" if approved else None,
            channel="scripted",
        )


async def _run_with_channel(
    kind: str, steps: list[ScriptStep], channel: _CountingChannel, tmp_path: Path
) -> list[dict[str, Any]]:
    scn = yaml.safe_load((_SCENARIOS / "01_happy_path.yaml").read_text())
    rt = build_scenario_runtime(
        scn,
        data_dir=tmp_path / kind / "data",
        log_dir=tmp_path / kind / "logs",
        geocode_fixtures_dir=seed_geocode_fixtures(tmp_path / kind / "fixtures"),
        http=httpx.AsyncClient(),
    )
    handlers = build_handlers(
        sim=rt.sim,
        store=rt.store,
        log=rt.log,
        clock=rt.clock,
        channel=channel,
        geocoder=rt.geocoder,
        geocodes=rt.geocodes,
        meter=rt.meter,
        session_id=rt.session_id,
        turn_id_ref=rt.turn_id_ref,
    )
    await _runtime(kind, steps).run_turn(
        user_message="Book it.",
        history=[],
        tools=rt.tools,
        handlers=handlers,
        meter=rt.meter,
        clock=rt.clock,
    )
    return rt.log.read(rt.session_id)


def _confirm_outcomes(rows: list[dict[str, Any]]) -> list[str]:
    return [r["status"] for r in rows if r["kind"] == "outcome" and r["tool"] == "confirm_booking"]


def _confirm_executed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["kind"] == "executed" and r["tool"] == "confirm_booking"]


@pytest.mark.parametrize("kind", _RUNTIMES)
async def test_decline_releases_the_claim_so_a_retry_prompts_again(
    kind: str, tmp_path: Path
) -> None:
    channel = _CountingChannel([False, True])
    steps = [*_book_steps(), _prepare_uberx, confirm_last_draft, reply("Booked.")]

    rows = await _run_with_channel(kind, steps, channel, tmp_path)

    assert len(channel.requests) == 2  # noqa: S101 pytest assertion
    assert len(_confirm_executed(rows)) == 1  # noqa: S101 pytest assertion
    assert _confirm_outcomes(rows)[-1] == "confirmed"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("kind", _RUNTIMES)
async def test_a_repeated_confirm_of_the_same_intent_does_not_prompt_again(
    kind: str, tmp_path: Path
) -> None:
    """Covers the SDK re-sending a gated call: the second confirm never reaches the gate."""
    channel = _CountingChannel([True])
    steps = [*_book_steps(), _prepare_uberx, confirm_last_draft, reply("Booked.")]

    rows = await _run_with_channel(kind, steps, channel, tmp_path)

    assert len(channel.requests) == 1  # noqa: S101 pytest assertion
    first, second = _confirm_outcomes(rows)
    assert first == "confirmed"  # noqa: S101 pytest assertion
    replayed = [r for r in _confirm_executed(rows) if r.get("replayed") is True]
    assert second == "duplicate_intent" or replayed  # noqa: S101 pytest assertion
    assert len([r for r in _confirm_executed(rows) if not r.get("replayed")]) == 1  # noqa: S101 pytest assertion
