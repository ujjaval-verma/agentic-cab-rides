"""Shared test fakes for port protocols."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, cast

import claude_agent_sdk as sdk
from anthropic import AsyncAnthropic
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import AGENT_MAX_TOKENS, MODEL_ID
from agentic_cab.core.ports import Clock, ConfirmationRequest, ConfirmationResult
from agentic_cab.core.types import AddressRef
from agentic_cab.tools.discover import DiscoverArgs
from agentic_cab.tools.geocode_ledger import GeocodeLedger

# Coordinates the shared discover fixtures pass for the "A" -> "B" route.
DEFAULT_COORDS: Mapping[str, tuple[float, float]] = {
    "A": (37.7749, -122.4194),
    "B": (37.7849, -122.4094),
}


def api_runtime(stub: Any) -> AnthropicApiRuntime:
    """An `AnthropicApiRuntime` over a sync stub client (`stub.messages.create(...)`).

    The stub is wrapped in an async client whose `messages.create` awaits nothing
    and returns the stub's response, so existing sync `MagicMock` scripts drive
    the async runtime unchanged.
    """

    async def _create(**kwargs: Any) -> Any:
        return stub.messages.create(**kwargs)

    client = cast(AsyncAnthropic, SimpleNamespace(messages=SimpleNamespace(create=_create)))
    return AnthropicApiRuntime(
        client, model=MODEL_ID, system_prompt=SYSTEM_PROMPT, max_tokens=AGENT_MAX_TOKENS
    )


# ---------- Scripted model runs, shared by both runtimes ----------

ToolCall = tuple[str, dict[str, Any]]
# One model step: given every tool result so far in the session (parsed JSON, in
# call order), return the tool calls to make next, or the final reply text.
ScriptStep = Callable[[list[dict[str, Any]]], list[ToolCall] | str]


def calls(*tool_calls: ToolCall) -> ScriptStep:
    """A step that makes fixed tool calls."""
    return lambda _results: list(tool_calls)


def reply(text: str) -> ScriptStep:
    """A step that ends the turn with `text`."""
    return lambda _results: text


def discover_from_geocodes(results: list[dict[str, Any]]) -> list[ToolCall]:
    """discover_options on the two most recent geocode results."""
    pickup, dropoff = (r["geocode_id"] for r in results if "geocode_id" in r)
    return [("discover_options", {"pickup_geocode_id": pickup, "dropoff_geocode_id": dropoff})]


def prepare_first_option(results: list[dict[str, Any]]) -> list[ToolCall]:
    return [("prepare_booking", {"option_id": results[-1]["options"][0]["option_id"]})]


def confirm_last_draft(results: list[dict[str, Any]]) -> list[ToolCall]:
    draft_id = next(r["draft_id"] for r in reversed(results) if "draft_id" in r)
    return [("confirm_booking", {"draft_id": draft_id})]


def cancel_last_booking(results: list[dict[str, Any]]) -> list[ToolCall]:
    booking_id = next(r["booking_id"] for r in reversed(results) if r.get("booking_id"))
    return [("cancel_booking", {"booking_id": booking_id})]


def prepare_steps() -> list[ScriptStep]:
    """geocode A -> geocode B -> discover -> prepare (no reply step)."""
    return [
        calls(("geocode_address", {"query": "A"})),
        calls(("geocode_address", {"query": "B"})),
        discover_from_geocodes,
        prepare_first_option,
    ]


_VOLATILE_ID = re.compile(r"\b(?:[0-7][0-9A-HJKMNP-TV-Z]{25}|toolu_\w+|[0-9a-f]{64})\b")


def normalize_ids(value: Any) -> Any:
    """Replace ULIDs, tool-use ids and sha256 digests with tokens by first appearance.

    Two runs that mint ids in the same order normalize to equal structures.
    """
    seen: dict[str, str] = {}

    def _token(match: re.Match[str]) -> str:
        return seen.setdefault(match.group(0), f"<id{len(seen)}>")

    return json.loads(_VOLATILE_ID.sub(_token, json.dumps(value, sort_keys=True)))


class ScriptedAnthropic:
    """Sync stub client for `api_runtime`: one script step per `messages.create` call.

    Responses are real `anthropic.types.Message`s, so the history the API runtime
    builds from them has the real `model_dump()` shape.
    """

    def __init__(
        self, steps: Sequence[ScriptStep], *, input_tokens: int = 100, output_tokens: int = 20
    ) -> None:
        self._steps = list(steps)
        self._usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens)
        self._n = 0
        self.messages = self

    def create(self, **kwargs: Any) -> Message:
        results = [
            json.loads(block["content"])
            for msg in kwargs["messages"]
            if msg["role"] == "user" and isinstance(msg["content"], list)
            for block in msg["content"]
            if block.get("type") == "tool_result"
        ]
        out = self._steps.pop(0)(results)
        self._n += 1
        if isinstance(out, str):
            content: list[Any] = [TextBlock(type="text", text=out)]
            stop = "end_turn"
        else:
            content = [
                ToolUseBlock(type="tool_use", id=f"toolu_api_{self._n}_{k}", name=name, input=args)
                for k, (name, args) in enumerate(out)
            ]
            stop = "tool_use"
        return Message(
            id=f"msg_{self._n}",
            type="message",
            role="assistant",
            model=MODEL_ID,
            content=content,
            stop_reason=stop,  # type: ignore[arg-type]
            stop_sequence=None,
            usage=self._usage,
        )


class FakeAgentSdk:
    """Stands in for `claude_agent_sdk.query` and `create_sdk_mcp_server`.

    `server_factory` records the `SdkMcpTool` list it is given; `query` records
    its `options`, then replays script steps until a reply step: tool calls go to
    the recorded tool handlers (as Claude Code would call the in-process MCP
    server) and real SDK message dataclasses are yielded, one assistant message
    per content block and one user message per tool result, as the CLI streams
    them. A resumed query keeps the session id; a fresh one gets a new id.
    """

    def __init__(
        self,
        steps: Sequence[ScriptStep],
        *,
        usage: Mapping[str, int] | None = None,
    ) -> None:
        self._steps = list(steps)
        self.usage = dict(usage or {"input_tokens": 100, "output_tokens": 20})
        self.server_calls: list[tuple[str, list[sdk.SdkMcpTool[Any]]]] = []
        self.options: list[sdk.ClaudeAgentOptions] = []
        self.prompts: list[str] = []
        self.tool_result_texts: list[str] = []
        self.results: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0
        self._sessions = 0
        self._n = 0

    def server_factory(
        self, name: str, version: str = "1.0.0", tools: list[sdk.SdkMcpTool[Any]] | None = None
    ) -> sdk.McpSdkServerConfig:
        del version
        self.server_calls.append((name, list(tools or [])))
        return cast(sdk.McpSdkServerConfig, {"type": "sdk", "name": name, "instance": None})

    async def query(
        self, *, prompt: str, options: sdk.ClaudeAgentOptions
    ) -> AsyncIterator[sdk.Message]:
        self.options.append(options)
        self.prompts.append(prompt)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if options.resume is not None:
                session_id = options.resume
            else:
                self._sessions += 1
                session_id = f"sdk-session-{self._sessions}"
            tools = {t.name: t for t in self.server_calls[-1][1]}
            yield sdk.SystemMessage(subtype="init", data={"session_id": session_id})
            final = ""
            while True:
                await asyncio.sleep(0)
                out = self._steps.pop(0)(self.results)
                self._n += 1
                if isinstance(out, str):
                    final = out
                    yield sdk.AssistantMessage(
                        content=[sdk.TextBlock(text=out)], model=MODEL_ID, message_id=f"m{self._n}"
                    )
                    break
                uses = [
                    sdk.ToolUseBlock(id=f"toolu_sdk_{self._n}_{k}", name=f"mcp__cab__{n}", input=a)
                    for k, (n, a) in enumerate(out)
                ]
                for use in uses:
                    yield sdk.AssistantMessage(
                        content=[use], model=MODEL_ID, message_id=f"m{self._n}"
                    )
                for use in uses:
                    called = await tools[use.name.removeprefix("mcp__cab__")].handler(use.input)
                    text = called["content"][0]["text"]
                    self.tool_result_texts.append(text)
                    self.results.append(json.loads(text))
                    yield sdk.UserMessage(
                        content=[sdk.ToolResultBlock(tool_use_id=use.id, content=called["content"])]
                    )
            yield sdk.ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id=session_id,
                usage=dict(self.usage),
                result=final,
            )
        finally:
            self.active -= 1

    def runtime(self) -> ClaudeAgentSdkRuntime:
        return ClaudeAgentSdkRuntime(
            model=MODEL_ID,
            system_prompt=SYSTEM_PROMPT,
            query=self.query,
            server_factory=self.server_factory,
        )


class StubGeocoder:
    """GeocoderPort fake: returns `Geocoded #<n>, Testville` for the n-th call.

    lat/lng come from `coords` (query -> (lat, lng)), so they agree with what a test
    passes to discover_options; an unknown query raises LookupError. Pass `error` to
    make every call raise it instead. `calls` records each query.
    """

    def __init__(
        self,
        *,
        coords: Mapping[str, tuple[float, float]] = DEFAULT_COORDS,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._coords = coords
        self._error = error

    async def geocode(self, query: str) -> AddressRef:
        self.calls.append(query)
        if self._error is not None:
            raise self._error
        lat, lng = self._coords[query]
        return AddressRef(
            raw=query,
            formatted=f"Geocoded #{len(self.calls)}, Testville",
            lat=lat,
            lng=lng,
            confidence=0.95,
            provider_metadata={"alternates": []},
        )


class CapturingChannel:
    """ConfirmationChannel fake: approves every request and keeps it in `captured`."""

    def __init__(self, clock: Clock) -> None:
        self.captured: list[ConfirmationRequest] = []
        self._clock = clock

    async def request(self, req: ConfirmationRequest) -> ConfirmationResult:
        self.captured.append(req)
        return ConfirmationResult(
            approved=True, reason="approved", approved_at=self._clock.now(), approver="spy"
        )


def seed_stops(ledger: GeocodeLedger, *, party_size: int = 1) -> DiscoverArgs:
    """Record the default "A" -> "B" geocoder refs and return DiscoverArgs naming them.

    The refs match what `StubGeocoder` returns for "A" then "B", so summaries read
    `Geocoded #1, Testville` / `Geocoded #2, Testville` at DEFAULT_COORDS.
    """
    ids: list[str] = []
    for n, query in enumerate(("A", "B"), start=1):
        lat, lng = DEFAULT_COORDS[query]
        ids.append(
            ledger.record(
                AddressRef(
                    raw=query,
                    formatted=f"Geocoded #{n}, Testville",
                    lat=lat,
                    lng=lng,
                    confidence=0.95,
                    provider_metadata={"alternates": []},
                )
            )
        )
    return DiscoverArgs(pickup_geocode_id=ids[0], dropoff_geocode_id=ids[1], party_size=party_size)
