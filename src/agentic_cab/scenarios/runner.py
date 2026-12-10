"""Loads a scenario YAML, runs the agent on the production wiring, writes the chat.

The deterministic adapters (FrozenClock, seeded sim, ScriptedConfirmationChannel,
fixture-only geocoding) and the tool handlers come from
`composition.build_scenario_runtime`, the same catalog wiring the REPL and web
use. Each user turn gets a fresh ULID `turn_id` (invariant 11). A scenario may declare
`clock.advance_before_turn`; the runner ticks the FrozenClock before that turn.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.chat_history import write_chat_history
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.model_runtime.replay import ReplayRuntime
from agentic_cab.adapters.model_runtime.replay_format import Source
from agentic_cab.agent.loop import run_turn
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.agent.session_seal import emit_session_seal
from agentic_cab.composition import (
    SCENARIO_GEOCODE_SUBDIR,
    ModelRuntimes,
    build_model_runtimes,
    build_recording_runtime,
    build_replay_runtime,
    build_scenario_runtime,
)
from agentic_cab.core.ids import new_turn_id
from agentic_cab.core.paths import session_chat_path
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.scenarios.invariants import evaluate


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())  # type: ignore[no-any-return]


def turn_advance(scn: dict[str, Any], turn_index: int) -> timedelta:
    """Clock advance declared for before user turn `turn_index` (zero when absent).

    Read from the YAML's `clock.advance_before_turn: {<turn index>: <seconds>}` and
    applied through `FrozenClock.tick`, so time passing in a scenario is declared,
    not read from the wall clock (invariant 9).
    """
    advances: dict[int, int] = scn.get("clock", {}).get("advance_before_turn") or {}
    return timedelta(seconds=advances.get(turn_index, 0))


_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_GEOCODE_FIXTURES = _REPO_ROOT / "fixtures" / "geocode"
# Per-scenario writable geocode layers live under `<data_dir>/scenario-geocode/<name>`.
_SCENARIO_GEOCODE_SUBDIR = SCENARIO_GEOCODE_SUBDIR


async def run_scenario(
    scenario_path: Path,
    data_dir: Path,
    log_dir: Path,
    geocode_fixtures_dir: Path | None = None,
    model_runtime: ModelRuntime | None = None,
    *,
    replay_fixtures_dir: Path | None = None,
) -> str:
    """Run a scenario end-to-end. Returns session_id.

    `model_runtime=None` means the runtime `AGENTIC_CAB_MODEL_RUNTIME` selects
    (read from `os.environ` here, at call time); tests inject one. With
    `replay_fixtures_dir` (and no `model_runtime`), the scenario's recorded
    turns are replayed from `<replay_fixtures_dir>/<name>/` instead: no model is
    called, a missing or stale recording raises, and every recorded turn must be
    used up (docs/MODEL_REPLAY.md).
    """
    scn = _load(scenario_path)
    owned_runtimes = None
    replay: ReplayRuntime | None = None
    if model_runtime is None and replay_fixtures_dir is not None:
        replay = build_replay_runtime(
            scn["name"], replay_fixtures_dir, user_turns=scn["user_turns"]
        )
        model_runtime = replay
    if model_runtime is None:
        owned_runtimes = build_model_runtimes(
            RuntimeSettings.from_env(os.environ), environ=os.environ
        )
        model_runtime = owned_runtimes.new()
    http_client = httpx.AsyncClient()
    try:
        rt = build_scenario_runtime(
            scn,
            data_dir=data_dir,
            log_dir=log_dir,
            geocode_fixtures_dir=(
                geocode_fixtures_dir
                if geocode_fixtures_dir is not None
                else _DEFAULT_GEOCODE_FIXTURES
            ),
            http=http_client,
        )
        history: list[dict[str, Any]] = []
        try:
            for i, user_msg in enumerate(scn["user_turns"]):
                advance = turn_advance(scn, i)
                if advance:
                    if not isinstance(rt.clock, FrozenClock):
                        raise TypeError("clock.advance_before_turn needs the scenario FrozenClock")
                    rt.clock.tick(advance)
                rt.turn_id_ref[0] = new_turn_id()
                _text, history = await run_turn(
                    model_runtime,
                    user_message=user_msg,
                    history=history,
                    tools=rt.tools,
                    handlers=rt.handlers,
                    meter=rt.meter,
                    clock=rt.clock,
                )
            if replay is not None:
                replay.assert_exhausted()
        finally:
            # Record calls made after the last gated drain (the final reply, read-only
            # turns). Inside `finally` so a run that raises still logs what it spent;
            # it never raises, so the client always closes and the run's error stands.
            emit_session_cost(
                meter=rt.meter,
                log=rt.log,
                clock=rt.clock,
                session_id=rt.session_id,
                reason="scenario_end",
            )
            # Seal the hash chain last; never raises either.
            emit_session_seal(
                log=rt.log, clock=rt.clock, session_id=rt.session_id, reason="scenario_end"
            )
            # End the runtime's session, owned or injected (one instance per
            # conversation): the SDK runtime deletes its transcripts. Never raises.
            model_runtime.close()
    finally:
        # A failing http close must not leak the owned runtimes (the `api` client).
        try:
            await http_client.aclose()
        finally:
            if owned_runtimes is not None:
                await owned_runtimes.aclose()

    # Persist chat for transcript renderer (one redacted JSON object per line)
    write_chat_history(session_chat_path(log_dir, rt.session_id), history)
    return rt.session_id


class ScenarioInvariantsFailedError(RuntimeError):
    """A recorded run broke its scenario's YAML invariants, so nothing was saved."""

    def __init__(self, failures: list[tuple[str, dict[str, Any]]]) -> None:
        super().__init__(f"scenario invariants failed: {failures}")
        self.failures = failures


async def record_scenario(
    scenario_path: Path,
    *,
    fixtures_root: Path,
    data_dir: Path,
    log_dir: Path,
    runtimes: ModelRuntimes,
    source: Source = "recorded",
    geocode_fixtures_dir: Path | None = None,
) -> Path:
    """Record one scenario's model turns into `<fixtures_root>/<name>/`; returns that dir.

    `runtimes.new()` (the default `sdk` runtime for `make record`) is wrapped in a
    `RecordingRuntime`; the scenario runs as usual, its YAML invariants must pass,
    and only then is the recording saved, which the secret/PII scan can still
    refuse. `runtimes` is closed here.
    """
    scn = _load(scenario_path)
    try:
        recorder = build_recording_runtime(runtimes.new(), scenario=scn["name"], source=source)
        session_id = await run_scenario(
            scenario_path,
            data_dir=data_dir,
            log_dir=log_dir,
            geocode_fixtures_dir=geocode_fixtures_dir,
            model_runtime=recorder,
        )
    finally:
        await runtimes.aclose()
    rows = JSONLActionLog(log_dir=log_dir).read(session_id)
    failures = [(kind, params) for kind, ok, params in evaluate(rows, scn["invariants"]) if not ok]
    if failures:
        raise ScenarioInvariantsFailedError(failures)
    directory = fixtures_root / scn["name"]
    recorder.save(directory)
    return directory
