"""`ModelRuntime` that plays recorded model turns: scenarios run with no model, key or quota.

`ReplayRuntime` reads `fixtures/model/<scenario>/` (format: `replay_format.py`)
and, for each user turn, plays the recorded steps in order: it records the
step's `LLMCall`s on the meter, then calls the **catalog handler** for each
recorded tool name with the recorded input (aliases resolved to this run's
ids). So the gate, fingerprint check, re-quote, idempotency and action log all
run for real, and in scenarios the `ScriptedConfirmationChannel` still owns
every y/n decision (invariant 2): a recording holds only the model's tool
inputs, never a channel decision, and replay never makes up an approval.

It fails loudly, never falling back to a live model (it takes no inner runtime):

- `ReplayFixtureMissing` when there is no recording (the message names
  `make record SCENARIO=<name>`);
- `ReplayMismatch` when the manifest drifted (model pin, system prompt, tool
  schema, scenario `user_turns`), when a turn's user message differs, when a
  handler's result differs from the recorded one after ID aliasing, when a
  recorded tool is not in the catalog, or when more turns are asked for than
  were recorded. `assert_exhausted()` raises when recorded turns are left.

Tool exceptions follow the port's contract: the handler's exception propagates
unchanged, no later tool call or model call of the turn is replayed, no history
is returned and the calls recorded before the failure stay on the meter. A
failed turn is not consumed, so it can be retried.

Imports `core/` only (invariant 1); built only in `agentic_cab.composition`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self

import structlog

from agentic_cab.adapters.model_runtime.replay_format import (
    TOOL_SCHEMA_CHANGED,
    IdAliaser,
    ReplayFixtureMissing,
    ReplayMismatch,
    StepRecord,
    TurnRecord,
    read_recording,
    to_json_value,
    tool_defs_sha256,
    tool_use_id,
)
from agentic_cab.core.ports import Clock, CostMeter, ToolCallable

__all__ = ["ReplayFixtureMissing", "ReplayMismatch", "ReplayRuntime"]

_log = structlog.get_logger(__name__)

RUNTIME_NAME = "replay"


class ReplayRuntime:
    """One scenario run's replay of `recording_dir` (one instance per run)."""

    def __init__(
        self: Self,
        recording_dir: Path,
        *,
        model: str,
        system_prompt: str,
        tools: Sequence[Mapping[str, Any]],
        user_turns: Sequence[str] | None = None,
    ) -> None:
        manifest, turns = read_recording(recording_dir)
        drift = manifest.drift(
            model=model, system_prompt=system_prompt, tools=tools, user_turns=user_turns
        )
        if drift:
            raise ReplayMismatch(
                f"model recording for scenario {recording_dir.name!r} is stale "
                f"({', '.join(drift)}): re-record with "
                f"`make record SCENARIO={recording_dir.name}`"
            )
        self._name = recording_dir.name
        self._turns = turns
        self._tool_defs_sha256 = manifest.tool_defs_sha256
        self._next = 0
        self._aliases = IdAliaser()

    def close(self: Self) -> None:
        """Nothing session-scoped to release. Idempotent, never raises."""

    def assert_exhausted(self: Self) -> None:
        """Raise unless every recorded turn was replayed."""
        if self._next != len(self._turns):
            raise ReplayMismatch(
                f"scenario {self._name!r} replayed {self._next} of {len(self._turns)} "
                "recorded turns"
            )

    async def run_turn(
        self: Self,
        *,
        user_message: str,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
        clock: Clock,
    ) -> tuple[str, list[dict[str, Any]]]:
        if tool_defs_sha256(tools) != self._tool_defs_sha256:
            raise ReplayMismatch(
                f"{TOOL_SCHEMA_CHANGED}: the turn's tools differ from the recording"
            )
        if self._next >= len(self._turns):
            raise ReplayMismatch(
                f"more turns than recorded: scenario {self._name!r} has "
                f"{len(self._turns)} recorded turns"
            )
        turn = self._turns[self._next]
        if user_message != turn.user_message:
            raise ReplayMismatch(f"user message drift at turn {self._next}")
        # Work on a copy: a failed turn leaves the alias map as it was.
        aliases = self._aliases.copy()
        new_messages = await self._play(turn, aliases, handlers, meter)
        final_text = str(aliases.resolve(turn.final_text))
        new_messages.append(
            {"role": "assistant", "content": [{"type": "text", "text": final_text}]}
        )
        self._aliases = aliases
        self._next += 1
        _log.info(
            "model_runtime.turn",
            runtime=RUNTIME_NAME,
            input_tokens=sum(c.input_tokens for s in turn.steps for c in s.llm_calls),
            output_tokens=sum(c.output_tokens for s in turn.steps for c in s.llm_calls),
        )
        return final_text, [*history, {"role": "user", "content": user_message}, *new_messages]

    async def _play(
        self: Self,
        turn: TurnRecord,
        aliases: IdAliaser,
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for step_no, step in enumerate(turn.steps):
            # Recorded before the tools they asked for, as the live runtimes do.
            for call in step.llm_calls:
                meter.record(call)
            if step.tool_calls:
                messages.extend(await self._tools(step, step_no, aliases, handlers))
        return messages

    async def _tools(
        self: Self,
        step: StepRecord,
        step_no: int,
        aliases: IdAliaser,
        handlers: Mapping[str, ToolCallable],
    ) -> list[dict[str, Any]]:
        uses: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for index, recorded in enumerate(step.tool_calls):
            handler = handlers.get(recorded.name)
            if handler is None:
                raise ReplayMismatch(f"recorded tool {recorded.name!r} is not in the catalog")
            args: dict[str, Any] = aliases.resolve(recorded.input)
            # A raise here ends the turn (the port's tool-exception contract).
            result = await handler(args)
            if aliases.alias(to_json_value(result)) != recorded.result:
                raise ReplayMismatch(
                    f"tool result drift at turn {self._next} step {step_no} call {index} "
                    f"({recorded.name}): the handler returned something other than the recording"
                )
            use_id = tool_use_id(self._next, step_no, index)
            uses.append({"type": "tool_use", "id": use_id, "name": recorded.name, "input": args})
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": use_id,
                    "content": json.dumps(result, default=str),
                }
            )
        return [{"role": "assistant", "content": uses}, {"role": "user", "content": results}]
