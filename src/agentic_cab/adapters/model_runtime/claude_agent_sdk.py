"""`ModelRuntime` on the Claude Agent SDK: the user's own Claude Code login.

The default runtime (`AGENTIC_CAB_MODEL_RUNTIME=sdk`); needs no
`ANTHROPIC_API_KEY`. Each turn runs one `query()` against the Claude Code CLI
with Claude Code's own behavior stripped away:

- `system_prompt` is the agent's prompt as a plain string, replacing the Claude
  Code preset;
- `tools=[]` disables every built-in tool, and the only tools that exist are the
  catalog's, served in-process as the `cab` MCP server (`strict_mcp_config`
  ignores any other MCP config); `allowed_tools=["mcp__cab__*"]` lets them run
  without a permission prompt;
- `setting_sources=[]` loads no filesystem settings, hooks or CLAUDE.md;
- `verbatim_prompts` delivers the user's text as written (no slash commands, no
  `@path` expansion);
- `model` is the pinned `core/constants.py::MODEL_ID` (invariant 9).

Invariant 2: each MCP tool calls the catalog's own handler closure, so the gated
tools still reach their `ConfirmationChannel` through the catalog and nowhere
else. The SDK permission layer only decides which tools exist; it never stands
in for the y/n decision.

Claude Code keeps the conversation, so a turn sends only the new user message
and resumes the previous turn's session. The `history` argument is advisory
(see the `ModelRuntime` port): it is never sent, and one that differs from the
history the last turn returned logs a `model_runtime.stale_history` warning
while the turn still runs. The returned history is rebuilt in the
same Anthropic shape the API runtime produces (tool names without the
`mcp__cab__` prefix). The SDK reports usage once per turn, so a turn records one
`LLMCall`, priced with `price_call` as an API-equivalent notional cost (never the
SDK's float `total_cost_usd`, invariant 10).

Constructing a runtime touches nothing: no subprocess, no auth check. Turns on
one instance run one at a time (an `asyncio.Lock`), so interleaved web turns
cannot race on the resumed session id.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from typing import Any, Self

import claude_agent_sdk as sdk
import structlog

from agentic_cab.core.ports import Clock, CostMeter, ToolCallable
from agentic_cab.core.pricing import price_call
from agentic_cab.core.types import LLMCall

log = structlog.get_logger(__name__)

RUNTIME_NAME = "sdk"
SERVER_NAME = "cab"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
ALLOWED_TOOLS = [f"{TOOL_PREFIX}*"]
_PROVIDER = "claude-agent-sdk"

QueryFn = Callable[..., AsyncIterator[sdk.Message]]
ServerFactory = Callable[..., sdk.McpSdkServerConfig]


class ClaudeAgentSdkTurnError(RuntimeError):
    """The SDK reported a failed turn. Carries the result subtype only, never prompt text."""


def _mcp_tool(tool_def: Mapping[str, Any], handler: ToolCallable) -> sdk.SdkMcpTool[Any]:
    """Wrap one catalog handler as an in-process MCP tool with the API path's payload."""

    async def _call(args: dict[str, Any]) -> dict[str, Any]:
        result = await handler(dict(args))
        return {"content": [{"type": "text", "text": json.dumps(result, default=str)}]}

    return sdk.tool(tool_def["name"], tool_def["description"], tool_def["input_schema"])(_call)


def _tool_result_text(content: str | list[dict[str, Any]] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(str(item.get("text", "")) for item in content if item.get("type") == "text")


def _assistant_blocks(message: sdk.AssistantMessage) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, sdk.TextBlock):
            blocks.append({"type": "text", "text": block.text})
        elif isinstance(block, sdk.ToolUseBlock):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name.removeprefix(TOOL_PREFIX),
                    "input": dict(block.input),
                }
            )
    return blocks


def _tool_result_blocks(message: sdk.UserMessage) -> list[dict[str, Any]]:
    if isinstance(message.content, str):
        return []
    blocks: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, sdk.ToolResultBlock):
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": block.tool_use_id,
                "content": _tool_result_text(block.content),
            }
            if block.is_error:
                result["is_error"] = True
            blocks.append(result)
    return blocks


def _append(new: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    """Merge consecutive same-role blocks into one message, as the API path builds them.

    The CLI streams one assistant message per content block and one user message
    per tool result; the API path has one assistant message per model call and
    one user message carrying all of its tool results.
    """
    if not blocks:
        return
    if new and new[-1]["role"] == role:
        new[-1]["content"].extend(blocks)
    else:
        new.append({"role": role, "content": blocks})


def _last_assistant_text(new: list[dict[str, Any]]) -> str:
    if not new or new[-1]["role"] != "assistant":
        return ""
    blocks: list[dict[str, Any]] = new[-1]["content"]
    return "".join(str(b["text"]) for b in blocks if b["type"] == "text")


def _usage_int(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) else 0


class ClaudeAgentSdkRuntime:
    """One user turn = one SDK `query()`; one `LLMCall` per `ResultMessage`."""

    def __init__(
        self: Self,
        *,
        model: str,
        system_prompt: str,
        query: QueryFn = sdk.query,
        server_factory: ServerFactory = sdk.create_sdk_mcp_server,
    ) -> None:
        self.model = model
        self.system_prompt = system_prompt
        self._query = query
        self._server_factory = server_factory
        self._session_id: str | None = None
        # The history the last successful turn returned: the conversation the
        # resumed session holds, as the caller should hand it back.
        self._last_history: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    def _options(self: Self, server: sdk.McpSdkServerConfig) -> sdk.ClaudeAgentOptions:
        return sdk.ClaudeAgentOptions(
            system_prompt=self.system_prompt,
            tools=[],
            allowed_tools=list(ALLOWED_TOOLS),
            setting_sources=[],
            mcp_servers={SERVER_NAME: server},
            strict_mcp_config=True,
            verbatim_prompts=True,
            model=self.model,
            resume=self._session_id,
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
        """Run one user turn through Claude Code; returns (final_text, new_history)."""
        async with self._lock:
            return await self._run_turn(
                user_message=user_message,
                history=history,
                tools=tools,
                handlers=handlers,
                meter=meter,
                clock=clock,
            )

    async def _run_turn(
        self: Self,
        *,
        user_message: str,
        history: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, ToolCallable],
        meter: CostMeter,
        clock: Clock,
    ) -> tuple[str, list[dict[str, Any]]]:
        self._check_history(history)
        server = self._server_factory(
            SERVER_NAME, tools=[_mcp_tool(t, handlers[t["name"]]) for t in tools]
        )
        new: list[dict[str, Any]] = []
        final_text: str | None = None
        start_ns = clock.monotonic_ns()
        stream = self._query(prompt=user_message, options=self._options(server))
        try:
            async for message in stream:
                if isinstance(message, sdk.AssistantMessage):
                    _append(new, "assistant", _assistant_blocks(message))
                elif isinstance(message, sdk.UserMessage):
                    _append(new, "user", _tool_result_blocks(message))
                elif isinstance(message, sdk.ResultMessage):
                    self._record(message, meter=meter, latency_ns=clock.monotonic_ns() - start_ns)
                    if message.is_error:
                        raise ClaudeAgentSdkTurnError(
                            f"Claude Agent SDK turn failed: {message.subtype}"
                        )
                    self._session_id = message.session_id
                    final_text = message.result
        finally:
            # `async for` leaves its iterator open when the body raises, which
            # would leave the Claude Code subprocess to garbage collection. The
            # SDK types `query()` as an `AsyncIterator`; it is a generator.
            if isinstance(stream, AsyncGenerator):
                await stream.aclose()
        if final_text is None:
            final_text = _last_assistant_text(new)
        self._last_history = [*history, {"role": "user", "content": user_message}, *new]
        return final_text, self._last_history

    def _check_history(self: Self, history: list[dict[str, Any]]) -> None:
        """Warn when `history` is not the one this runtime last returned.

        The model sees the resumed session, not `history`, so a mismatch means
        the caller's record and the model's context have diverged (e.g. two web
        POSTs that both read the pre-turn history). The turn still runs: failing
        it would break the web flow. Logs lengths only, never message text.
        """
        if history != self._last_history:
            log.warning(
                "model_runtime.stale_history",
                runtime=RUNTIME_NAME,
                history_len=len(history),
                expected_len=len(self._last_history),
            )

    def _record(
        self: Self, result: sdk.ResultMessage, *, meter: CostMeter, latency_ns: int
    ) -> None:
        usage: Mapping[str, Any] = result.usage or {}
        input_tokens = _usage_int(usage, "input_tokens")
        output_tokens = _usage_int(usage, "output_tokens")
        cache_read = _usage_int(usage, "cache_read_input_tokens")
        cache_creation = _usage_int(usage, "cache_creation_input_tokens")
        meter.record(
            LLMCall(
                provider=_PROVIDER,
                model=self.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_creation,
                cost_microcents=price_call(
                    model=self.model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_input_tokens=cache_read,
                    cache_creation_input_tokens=cache_creation,
                ),
                latency_ms=latency_ns // 1_000_000,
            )
        )
        log.info(
            "model_runtime.turn",
            runtime=RUNTIME_NAME,
            input_tokens=input_tokens + cache_read + cache_creation,
            output_tokens=output_tokens,
        )
