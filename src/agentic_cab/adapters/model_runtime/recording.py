"""`RecordingRuntime`: records any `ModelRuntime`'s turns for `ReplayRuntime` (`make record`).

It wraps an inner runtime and delegates every turn to it, putting a capture
layer around the two things the port hands over:

- `meter`: each `LLMCall` the inner runtime records is forwarded to the real
  meter (so gated outcome rows drain it as before) and starts or extends the
  current step;
- `handlers`: each catalog closure is wrapped, so a tool call's input and the
  JSON result its handler returned are captured, in the order the calls start
  (results are aliased in that order too, even if they complete out of order).
  The wrapper awaits the same closure, so the gate keeps its channel
  (invariant 2); a channel's y/n decision is never captured as such.

Only port-level data is kept (format: `replay_format.py`): no SDK session
id, message id, tool-use id, config path or transport frame. Per-run ids are
aliased (`IdAliaser`).

`save(directory)` renders the manifest and turns, runs the injected secret/PII
`scan` (composition passes `scripts/check_secrets.py::scan_text`) over that
exact text and refuses to write anything if it matches (invariants 8 and 15).
A turn whose inner runtime raises is not recorded.

Imports `core/` only (invariant 1); built only in `agentic_cab.composition`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from agentic_cab.adapters.model_runtime.replay_format import (
    IdAliaser,
    Manifest,
    Source,
    StepRecord,
    ToolCallRecord,
    TurnRecord,
    render_recording,
    to_json_value,
    write_recording,
)
from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime, ToolCallable
from agentic_cab.core.types import LLMCall

# Returns the names of the patterns that matched `text` (never the matched text).
SecretScan = Callable[[str], Sequence[str]]


class RecordingRejected(Exception):  # noqa: N818 the name states the outcome
    """The secret/PII scan matched the rendered recording, so nothing was written."""


@dataclass
class _Call:
    name: str
    input: dict[str, Any]
    raw: Any = None
    done: bool = False
    result: Any = None


@dataclass
class _Step:
    llm_calls: list[LLMCall] = field(default_factory=list[LLMCall])
    calls: list[_Call] = field(default_factory=list[_Call])
    aliased: int = 0

    def alias_completed(self: Self, aliases: IdAliaser) -> None:
        """Alias the results of the completed calls at the head of the slot order.

        Replay mints `@id:N` running the calls one by one in slot (start) order,
        so a result is aliased only once every call that started before it has
        completed: calls that run in parallel and finish out of order still get
        the numbering replay gives them.
        """
        while self.aliased < len(self.calls) and self.calls[self.aliased].done:
            call = self.calls[self.aliased]
            call.result = aliases.alias(call.raw)
            self.aliased += 1


class _TurnCapture:
    """One turn's steps, built from the meter and handler events in arrival order."""

    def __init__(self: Self, aliases: IdAliaser) -> None:
        self.aliases = aliases
        self.steps: list[_Step] = []

    def on_llm_call(self: Self, call: LLMCall) -> None:
        # A model call after a tool call starts the next step.
        if not self.steps or self.steps[-1].calls:
            self.steps.append(_Step())
        self.steps[-1].llm_calls.append(call)

    def wrap(self: Self, name: str, handler: ToolCallable) -> ToolCallable:
        async def _capture(args: dict[str, Any]) -> dict[str, Any]:
            if not self.steps:
                self.steps.append(_Step())
            # Slot taken when the call starts, so the order is the order the model asked.
            step = self.steps[-1]
            entry = _Call(name=name, input=self.aliases.alias_known(to_json_value(args)))
            step.calls.append(entry)
            result = await handler(args)
            entry.raw = to_json_value(result)
            entry.done = True
            step.alias_completed(self.aliases)
            return result

        return _capture

    def finish(self: Self, user_message: str, final_text: str) -> TurnRecord:
        return TurnRecord(
            user_message=user_message,
            steps=tuple(
                StepRecord(
                    llm_calls=tuple(s.llm_calls),
                    tool_calls=tuple(
                        ToolCallRecord(name=c.name, input=c.input, result=c.result) for c in s.calls
                    ),
                )
                for s in self.steps
            ),
            final_text=str(self.aliases.alias_known(final_text)),
        )


class _CapturingMeter:
    """Forwards to the session's meter and tells the capture about each call."""

    def __init__(self: Self, inner: CostMeter, capture: _TurnCapture) -> None:
        self._inner = inner
        self._capture = capture

    def record(self: Self, call: LLMCall) -> None:
        self._capture.on_llm_call(call)
        self._inner.record(call)

    def drain(self: Self) -> list[LLMCall]:
        return self._inner.drain()


class RecordingRuntime:
    """Records one session's turns on `inner` (one instance per session)."""

    def __init__(
        self: Self,
        inner: ModelRuntime,
        *,
        scenario: str,
        model: str,
        system_prompt: str,
        scan: SecretScan,
        source: Source = "recorded",
    ) -> None:
        self._inner = inner
        self._scenario = scenario
        self._model = model
        self._system_prompt = system_prompt
        self._scan = scan
        self._source: Source = source
        self._tools: list[dict[str, Any]] | None = None
        self._turns: list[TurnRecord] = []
        self._aliases = IdAliaser()

    def close(self: Self) -> None:
        """Ends the inner runtime's session. Never raises (the inner close never does)."""
        self._inner.close()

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
        if self._tools is None:
            self._tools = [dict(t) for t in tools]
        # Work on a copy: a failed turn is not recorded and leaves the alias map as it was.
        capture = _TurnCapture(self._aliases.copy())
        text, new_history = await self._inner.run_turn(
            user_message=user_message,
            history=history,
            tools=tools,
            handlers={name: capture.wrap(name, h) for name, h in handlers.items()},
            meter=_CapturingMeter(meter, capture),
            clock=clock,
        )
        self._turns.append(capture.finish(user_message, text))
        self._aliases = capture.aliases
        return text, new_history

    def save(self: Self, directory: Path) -> None:
        """Write the recording, unless the secret/PII scan matches it."""
        if self._tools is None:
            raise RecordingRejected("nothing to save: no turn was recorded")
        manifest = Manifest.build(
            scenario=self._scenario,
            source=self._source,
            model=self._model,
            system_prompt=self._system_prompt,
            tools=self._tools,
            user_turns=[t.user_message for t in self._turns],
        )
        hits = sorted(
            {name for text in render_recording(manifest, self._turns) for name in self._scan(text)}
        )
        if hits:
            raise RecordingRejected(
                f"recording not written: the secret/PII scan matched {', '.join(hits)}"
            )
        write_recording(directory, manifest, self._turns)
