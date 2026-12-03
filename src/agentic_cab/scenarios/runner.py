"""Loads a scenario YAML, runs the agent on the production wiring, writes the chat.

The deterministic adapters (FrozenClock, seeded sim, ScriptedConfirmationChannel,
fixture-only geocoding) and the tool handlers come from
`composition.build_scenario_runtime`, the same catalog wiring the REPL and web
use. Each user turn gets a fresh ULID `turn_id` (invariant 11). The model runtime
is injectable; by default it is the one `AGENTIC_CAB_MODEL_RUNTIME` selects.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import yaml

from agentic_cab.adapters.chat_history import write_chat_history
from agentic_cab.agent.loop import run_turn
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.composition import (
    SCENARIO_GEOCODE_SUBDIR,
    build_model_runtime,
    build_scenario_runtime,
)
from agentic_cab.core.ids import new_turn_id
from agentic_cab.core.paths import session_chat_path
from agentic_cab.core.ports import ModelRuntime
from agentic_cab.core.settings import RuntimeSettings


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())  # type: ignore[no-any-return]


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
) -> str:
    """Run a scenario end-to-end. Returns session_id."""
    scn = _load(scenario_path)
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
        runtime = model_runtime or build_model_runtime(
            RuntimeSettings.from_env(os.environ), environ=os.environ
        )
        history: list[dict[str, Any]] = []
        try:
            for user_msg in scn["user_turns"]:
                rt.turn_id_ref[0] = new_turn_id()
                _text, history = await run_turn(
                    runtime,
                    user_message=user_msg,
                    history=history,
                    tools=rt.tools,
                    handlers=rt.handlers,
                    meter=rt.meter,
                    clock=rt.clock,
                )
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
    finally:
        await http_client.aclose()

    # Persist chat for transcript renderer (one redacted JSON object per line)
    write_chat_history(session_chat_path(log_dir, rt.session_id), history)
    return rt.session_id
