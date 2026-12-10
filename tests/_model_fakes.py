"""Scripted model fakes shared by both `ModelRuntime` adapters' tests.

`ScriptedBrain` stands in for the model. It is driven one step at a time: each
step sees the user message of the current turn plus every tool result so far
(this turn's and earlier turns'), and returns either the next tool calls or the
final text, with a fixed usage per step. Both runtime fakes drive the same
brain, so the API and SDK runtimes can be compared call for call:

- `FakeAsyncAnthropic` (here) serves it as `messages.create` responses;
- `tests/_fake_claude_cli.py::FakeClaudeCli` plays it as the Claude Code CLI.

No network, no API key, no Claude Code login.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from agentic_cab.core.constants import MODEL_ID


@dataclass(frozen=True)
class ToolCall:
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class StepUsage:
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass(frozen=True)
class Step:
    """One model response: tool calls (non-empty) or the final `text`.

    `thinking`, when set, is a leading thinking block in the same message. Only the fake
    Claude Code CLI emits it; `FakeAsyncAnthropic` ignores it."""

    tool_calls: tuple[ToolCall, ...] = ()
    text: str = ""
    usage: StepUsage = StepUsage(input_tokens=100, output_tokens=20)
    thinking: str = ""


@dataclass(frozen=True)
class ToolResult:
    name: str
    payload: Any


@dataclass
class BrainContext:
    """What one step sees: this turn's user message and every result so far."""

    user_message: str
    turn_index: int
    step_index: int
    results: list[ToolResult]

    def last(self, name: str) -> Any:
        """The latest result of tool `name` (this turn or an earlier one)."""
        for r in reversed(self.results):
            if r.name == name:
                return r.payload
        raise LookupError(f"no {name} result yet")


StepFn = Callable[[BrainContext], Step]


def call(name: str, **args: Any) -> ToolCall:
    return ToolCall(name=name, input=args)


def tools(*calls: ToolCall, usage: StepUsage | None = None, thinking: str = "") -> Step:
    return Step(tool_calls=calls, usage=usage or Step().usage, thinking=thinking)


def reply(text: str, usage: StepUsage | None = None, thinking: str = "") -> Step:
    return Step(text=text, usage=usage or Step().usage, thinking=thinking)


def _default_usage(turn: int, step: int) -> StepUsage:
    """Distinct, deterministic usage per step so recorded calls can be told apart."""
    return StepUsage(input_tokens=1000 + 100 * turn + 10 * step, output_tokens=50 + step)


@dataclass
class ScriptedBrain:
    """Plays `turns[i]` for the i-th user turn, one step per model call.

    Each entry is a `Step` or a function of the `BrainContext` returning one (so
    later steps can read ids out of earlier tool results). A step built with the
    default usage gets a per-(turn, step) usage instead. A new turn starts when
    `begin_turn` is called; `results` accumulate across turns.
    """

    turns: Sequence[Sequence[Step | StepFn]]
    results: list[ToolResult] = field(default_factory=list)
    turn_index: int = -1
    step_index: int = 0
    user_message: str = ""

    def begin_turn(self, user_message: str) -> None:
        self.turn_index += 1
        self.step_index = 0
        self.user_message = user_message

    def add_result(self, name: str, content: str) -> None:
        try:
            payload: Any = json.loads(content)
        except ValueError:
            payload = content
        self.results.append(ToolResult(name=name, payload=payload))

    def next_step(self) -> Step:
        script = self.turns[self.turn_index]
        entry = script[self.step_index]
        ctx = BrainContext(
            user_message=self.user_message,
            turn_index=self.turn_index,
            step_index=self.step_index,
            results=list(self.results),
        )
        step = entry(ctx) if callable(entry) else entry
        if step.usage == Step().usage:
            step = replace(step, usage=_default_usage(self.turn_index, self.step_index))
        self.step_index += 1
        return step


def tool_use_id(turn: int, step: int, index: int) -> str:
    """Deterministic tool-use id shared by both fakes."""
    return f"toolu_t{turn:02d}s{step:02d}i{index:02d}"


def message_id(turn: int, step: int) -> str:
    return f"msg_t{turn:02d}s{step:02d}"


# ---------- FakeAsyncAnthropic ----------


def _tool_names_by_id(messages: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {}
    for m in messages:
        if m["role"] == "assistant" and isinstance(m["content"], list):
            for b in m["content"]:
                if b.get("type") == "tool_use":
                    names[b["id"]] = b["name"]
    return names


class _FakeMessages:
    def __init__(self, owner: FakeAsyncAnthropic) -> None:
        self._owner = owner

    async def create(self, **kwargs: Any) -> Message:
        return await self._owner.create(**kwargs)


class FakeAsyncAnthropic:
    """`AsyncAnthropic` stand-in that serves a `ScriptedBrain` from `messages.create`.

    The last message decides what the brain sees: a plain user string starts a
    new turn; a list of `tool_result` blocks feeds those results to the brain.
    `calls` records each request's kwargs; `before_create` (async) runs before
    each response, so a test can hold a call pending. `closed` is set by `close`.
    """

    def __init__(
        self,
        brain: ScriptedBrain,
        *,
        before_create: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.brain = brain
        self.messages = _FakeMessages(self)
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self._before_create = before_create

    async def close(self) -> None:
        self.closed = True

    async def create(self, **kwargs: Any) -> Message:
        self.calls.append(kwargs)
        if self._before_create is not None:
            await self._before_create()
        messages: list[dict[str, Any]] = kwargs["messages"]
        last = messages[-1]
        if isinstance(last["content"], str):
            self.brain.begin_turn(last["content"])
        else:
            names = _tool_names_by_id(messages)
            for block in last["content"]:
                self.brain.add_result(names[block["tool_use_id"]], block["content"])
        turn, step_no = self.brain.turn_index, self.brain.step_index
        step = self.brain.next_step()
        usage = Usage(
            input_tokens=step.usage.input_tokens,
            output_tokens=step.usage.output_tokens,
            cache_read_input_tokens=step.usage.cache_read_input_tokens,
            cache_creation_input_tokens=step.usage.cache_creation_input_tokens,
        )
        if step.tool_calls:
            content: list[Any] = [
                ToolUseBlock(
                    type="tool_use",
                    id=tool_use_id(turn, step_no, i),
                    name=tc.name,
                    input=tc.input,
                )
                for i, tc in enumerate(step.tool_calls)
            ]
            stop_reason = "tool_use"
        else:
            content = [TextBlock(type="text", text=step.text)]
            stop_reason = "end_turn"
        return Message(
            id=message_id(turn, step_no),
            type="message",
            role="assistant",
            model=MODEL_ID,
            content=content,
            stop_reason=stop_reason,
            stop_sequence=None,
            usage=usage,
        )


def released_by(event: asyncio.Event) -> Callable[[], Awaitable[None]]:
    """A `before_create` hook that waits until `event` is set."""

    async def _wait() -> None:
        await event.wait()

    return _wait


# ---------- injecting a model into the surfaces ----------


class AwaitingClient:
    """Serves a synchronous stub client (a `MagicMock` whose `messages.create`
    returns responses) as the `AsyncAnthropic` shape the API runtime awaits."""

    def __init__(self, sync_client: Any) -> None:
        self.sync_client = sync_client
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        return self.sync_client.messages.create(**kwargs)

    async def close(self) -> None:
        self.sync_client.close()


def api_runtimes(client: Any) -> Any:
    """`ModelRuntimes` in `api` mode over `client`, built by the real composition root.

    `client` is either an async client (`FakeAsyncAnthropic`) or a synchronous
    stub, which is wrapped in `AwaitingClient`. Pass the result as
    `model_runtimes=` / `model_runtimes_factory=`, or patch it in for
    `build_model_runtimes` where a surface looks that up.
    """
    from agentic_cab.composition import build_model_runtimes
    from agentic_cab.core.settings import RuntimeSettings

    async_client: Any = client if isinstance(client, FakeAsyncAnthropic) else AwaitingClient(client)
    return build_model_runtimes(
        RuntimeSettings.from_env({"AGENTIC_CAB_MODEL_RUNTIME": "api"}),
        environ={},
        api_client_factory=lambda: async_client,
    )
