"""`ModelRuntime` over the Claude Agent SDK: the user's own Claude Code login.

Each `run_turn` runs one `claude_agent_sdk.query()` (one Claude Code child
process, or the injected transport) under a per-instance lock:

- **Tools.** Every catalog tool is exposed as an in-process MCP tool on server
  `cab`, whose wrapper awaits the **same** catalog closure (`handlers[name]`),
  so the gated tools still reach their `ConfirmationChannel` only through the
  catalog (invariant 2). Built-in Claude Code tools are off (`tools=[]`), only
  `mcp__cab__*` is allowed, no filesystem settings are loaded
  (`setting_sources=[]`) and no other MCP config is read. These options limit
  which tools exist; they never stand in for the y/n decision.
- **Tool exceptions** follow the port's contract. The SDK's own MCP wrapper
  would turn a raising handler into an `isError` result for the model, so our
  wrapper catches the exception itself, stores it, signals an abort and parks:
  no result for the failed call ever reaches the CLI or the model. The
  consumer then closes the query (which cancels the parked call and ends the
  child process) and re-raises that same exception. A call the SDK rejects
  before our wrapper runs (schema-invalid arguments) ends the turn the same
  way with `ToolCallRejected`.
- **Session.** Each turn resumes the last committed Claude Code session and
  forks it (`fork_session=True`); the pointer only advances when a turn
  succeeds, so a failed turn is invisible to the next one, like the API path's
  unchanged history. Claude Code writes every session (each fork holds the
  whole conversation, raw text included) as a transcript under its config dir.
  The runtime names each fork before its turn starts (`session_id`, from the
  injected `session_id_factory`), and also records every session id its
  messages report (init `system`, assistant and result messages, failed turns
  included) in case a CLI ignores the pinned id. Those ids are deleted with
  `claude_agent_sdk.delete_session`: a failed turn deletes its own fork when
  it ends (and its ids are retried by the next purge), a successful turn
  deletes every other one except its own (the next turn's resume point), and
  `close()` deletes that last one; a turn still in flight at `close()` deletes
  its own when it ends. Persistence is deliberately not
  redirected: the SDK has no option to turn it off without losing resume,
  `CLAUDE_CONFIG_DIR` in `env` would hide the user's login, and a
  `session_store` only adds a second copy (docs/ARCHITECTURE.md, invariant 8).
- **Metering.** One `LLMCall` per distinct assistant `message_id`, from the
  message's own `usage`, priced with `core/pricing.py::price_call` (integer
  microcents; the SDK's float `total_cost_usd` is never read). A call is
  recorded before any tool it asked for runs, so gated outcome rows see the
  same calls as on the API path. Each call carries the runtime's `cost_basis`,
  set at construction: `api_equivalent` (the default) is notional, since a
  subscription is not billed per token; composition passes `billed` when an
  API key is in play. Claude Code's per-message `output_tokens` is a streaming
  snapshot, so at the result the turn's output is reconciled to
  `ResultMessage.usage.output_tokens`: the final call (still pending then) takes
  the remainder. Calls already recorded never change; if the total cannot be
  met, `model_runtime.sdk.output_unreconciled` logs counts only.
- **History.** SDK messages are translated back into the Anthropic-shaped
  history the API runtime builds (`mcp__cab__` prefix stripped).

Construction does no I/O: no subprocess, no auth check. `temperature` is never
sent (invariant 9). The `model_runtime.turn` event carries only the runtime
name and token counts (invariant 8).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Self

import structlog
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    Message,
    ResultMessage,
    SdkMcpTool,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Transport,
    UserMessage,
    create_sdk_mcp_server,
    delete_session,
    query,
    tool,
)

from agentic_cab.core.ports import Clock, CostMeter, ToolCallable
from agentic_cab.core.pricing import price_call
from agentic_cab.core.types import CostBasis, LLMCall

_log = structlog.get_logger(__name__)

RUNTIME_NAME = "sdk"
PROVIDER = "claude-agent-sdk"
SERVER_NAME = "cab"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"

TransportFactory = Callable[[ClaudeAgentOptions], Transport]


class ToolCallRejected(Exception):  # noqa: N818 the name states the outcome
    """Claude Code rejected a tool call before our handler ran (e.g. invalid arguments)."""

    def __init__(self: Self, tool_name: str) -> None:
        super().__init__(f"tool call rejected before it ran: {tool_name}")
        self.tool_name = tool_name


class ClaudeCodeError(RuntimeError):
    """Claude Code ended a turn with an error result, or without any result."""


def _int(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) else 0


def _strip_prefix(name: str) -> str:
    return name.removeprefix(TOOL_PREFIX)


def _result_text(content: str | list[dict[str, Any]] | None) -> str:
    """The text the model saw for one tool result (MCP text blocks joined)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(str(b.get("text", "")) for b in content if b.get("type") == "text")


async def _park() -> None:
    """Never return: the failed call's result must not reach the CLI or the model."""
    await asyncio.Event().wait()


@dataclass
class _PendingCall:
    usage: Mapping[str, Any]
    latency_ms: int
    # Set from `ResultMessage.usage` at the end of the turn; replaces the streamed count.
    output_override: int | None = None

    @property
    def output_tokens(self: Self) -> int:
        if self.output_override is not None:
            return self.output_override
        return _int(self.usage, "output_tokens")


class _Turn:
    """One turn's mutable state, shared by the consumer loop and the tool wrappers."""

    def __init__(
        self: Self, *, model: str, meter: CostMeter, clock: Clock, cost_basis: CostBasis
    ) -> None:
        self.model = model
        self.cost_basis: CostBasis = cost_basis
        self.meter = meter
        self.clock = clock
        self.last_boundary_ns = clock.monotonic_ns()
        self.abort = asyncio.Event()
        self.error: BaseException | None = None
        # Tool-use blocks the consumer has seen, and wrapper calls started, per tool name.
        self.seen: dict[str, int] = {}
        self.started: dict[str, int] = {}
        self.seen_changed = asyncio.Event()
        self.pending: dict[str, _PendingCall] = {}
        self.recorded: set[str] = set()
        self.tool_names: dict[str, str] = {}
        self.new_messages: list[dict[str, Any]] = []
        self.last_message_id: str | None = None
        self.final_text = ""
        self.session_id: str | None = None
        # Every Claude Code session id this turn's messages report (each one is
        # a transcript on disk), failed turns included.
        self.session_ids: set[str] = set()
        self.input_tokens = 0
        self.output_tokens = 0

    def fail(self: Self, error: BaseException) -> None:
        if self.error is None:
            self.error = error
        self.abort.set()

    # ---------- metering ----------

    def note_assistant(self: Self, message_id: str, usage: Mapping[str, Any] | None) -> None:
        now = self.clock.monotonic_ns()
        if message_id in self.recorded:
            return
        if message_id in self.pending:
            if usage is not None:
                self.pending[message_id].usage = usage
            return
        self.pending[message_id] = _PendingCall(
            usage=usage or {}, latency_ms=(now - self.last_boundary_ns) // 1_000_000
        )
        self.last_boundary_ns = now

    def flush(self: Self) -> None:
        """Record every pending model call on the meter, in arrival order."""
        for message_id, call in self.pending.items():
            input_tokens = _int(call.usage, "input_tokens")
            output_tokens = call.output_tokens
            cache_read = _int(call.usage, "cache_read_input_tokens")
            cache_creation = _int(call.usage, "cache_creation_input_tokens")
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.meter.record(
                LLMCall(
                    provider=PROVIDER,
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
                    latency_ms=call.latency_ms,
                    cost_basis=self.cost_basis,
                )
            )
            self.recorded.add(message_id)
        self.pending.clear()

    # ---------- tool-call ordering ----------

    async def before_handler(self: Self, name: str) -> None:
        """Wait until the consumer has seen the tool_use this call answers, then
        record the model calls so far, so a handler that drains the meter sees them."""
        self.started[name] = self.started.get(name, 0) + 1
        while self.seen.get(name, 0) < self.started[name] and not self.abort.is_set():
            self.seen_changed.clear()
            await self.seen_changed.wait()
        self.flush()

    # ---------- history ----------

    def on_assistant(self: Self, msg: AssistantMessage) -> None:
        if msg.parent_tool_use_id is not None:
            return
        message_id = msg.message_id or f"anonymous-{len(self.new_messages)}"
        self.note_assistant(message_id, msg.usage)
        blocks: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextBlock):
                blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, ToolUseBlock):
                name = _strip_prefix(block.name)
                self.tool_names[block.id] = name
                self.seen[name] = self.seen.get(name, 0) + 1
                blocks.append(
                    {"type": "tool_use", "id": block.id, "name": name, "input": block.input}
                )
        if message_id == self.last_message_id and self.new_messages:
            self.new_messages[-1]["content"].extend(blocks)
        else:
            self.new_messages.append({"role": "assistant", "content": blocks})
            self.final_text = ""
        self.last_message_id = message_id
        self.final_text += "".join(b["text"] for b in blocks if b["type"] == "text")
        self.seen_changed.set()

    def on_user(self: Self, msg: UserMessage) -> None:
        if msg.parent_tool_use_id is not None or isinstance(msg.content, str):
            return
        results: list[dict[str, Any]] = []
        for block in msg.content:
            if not isinstance(block, ToolResultBlock):
                continue
            if block.is_error:
                # Our wrapper never returns an error result, so the SDK or the CLI
                # rejected this call before it reached the handler.
                self.fail(ToolCallRejected(self.tool_names.get(block.tool_use_id, "unknown")))
                return
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.tool_use_id,
                    "content": _result_text(block.content),
                }
            )
        if not results:
            return
        last = self.new_messages[-1] if self.new_messages else None
        if last is not None and last["role"] == "user":
            last["content"].extend(results)
        else:
            self.new_messages.append({"role": "user", "content": results})
        self.last_message_id = None

    def reconcile_output(self: Self, result_total: int) -> None:
        """Make the turn's recorded output tokens add up to `result_total`.

        Claude Code's per-message `usage` is a streaming snapshot, not the final
        count; the result's is. The turn's last pending call is its final text
        message (a tool call flushes everything before it), so it takes whatever
        the result total leaves over. Calls already recorded cannot change: if
        the remainder is negative, or nothing is pending, they stay as they are
        and only counts are logged (invariant 8)."""
        pending = list(self.pending.values())
        others = sum(call.output_tokens for call in pending[:-1])
        remainder = result_total - self.output_tokens - others
        if pending and remainder >= 0:
            pending[-1].output_override = remainder
            return
        recorded = self.output_tokens + sum(call.output_tokens for call in pending)
        if recorded != result_total:
            _log.warning(
                "model_runtime.sdk.output_unreconciled",
                runtime=RUNTIME_NAME,
                result_output_tokens=result_total,
                recorded_output_tokens=recorded,
            )

    def on_result(self: Self, msg: ResultMessage) -> None:
        result_total = (msg.usage or {}).get("output_tokens")
        if isinstance(result_total, int):
            self.reconcile_output(result_total)
        self.flush()
        if msg.is_error:
            self.fail(ClaudeCodeError(f"Claude Code returned an error result: {msg.subtype}"))
            return
        self.session_id = msg.session_id

    def note_session(self: Self, msg: Message) -> None:
        """Remember the session id a message reports, so `close()` can delete it."""
        session_id: object = None
        if isinstance(msg, AssistantMessage | ResultMessage):
            session_id = msg.session_id
        elif isinstance(msg, SystemMessage) and msg.subtype == "init":
            session_id = msg.data.get("session_id")
        if isinstance(session_id, str) and session_id:
            self.session_ids.add(session_id)

    def on_message(self: Self, msg: Message) -> None:
        if isinstance(msg, AssistantMessage):
            self.on_assistant(msg)
        elif isinstance(msg, UserMessage):
            self.on_user(msg)
        elif isinstance(msg, ResultMessage):
            self.on_result(msg)


def _wrap(
    spec: Mapping[str, Any], handlers: Mapping[str, ToolCallable], turn: _Turn
) -> SdkMcpTool[Any]:
    """One MCP tool that awaits the catalog closure `handlers[name]` (looked up at
    call time, as on the API path) and returns its JSON result."""
    name = str(spec["name"])

    async def _call(args: dict[str, Any]) -> dict[str, Any]:
        if turn.abort.is_set():
            await _park()
        await turn.before_handler(name)
        if turn.abort.is_set():
            await _park()
        try:
            result = await handlers[name](args)
        except Exception as exc:
            turn.fail(exc)
            await _park()
            raise  # unreachable: _park never returns
        text = json.dumps(result, default=str)
        return {"content": [{"type": "text", "text": text}]}

    return tool(name, str(spec.get("description", "")), dict(spec["input_schema"]))(_call)


class ClaudeAgentSdkRuntime:
    """One session's runtime on the user's Claude Code login (one instance per session)."""

    def __init__(
        self: Self,
        *,
        model: str,
        system_prompt: str,
        transport_factory: TransportFactory | None = None,
        session_id_factory: Callable[[], str] = lambda: str(uuid.uuid4()),
        cost_basis: CostBasis = "api_equivalent",
    ) -> None:
        self._model = model
        self._cost_basis: CostBasis = cost_basis
        self._system_prompt = system_prompt
        self._transport_factory = transport_factory
        # Names each turn's fork before the turn starts (a UUID, as the SDK requires).
        self._session_id_factory = session_id_factory
        self._session_id: str | None = None
        self._lock = asyncio.Lock()
        # Every Claude Code session (transcript) this runtime's turns created.
        self._created: set[str] = set()
        self._closed = False

    def close(self: Self) -> None:
        """Delete every Claude Code transcript this session created. Idempotent,
        never raises. A turn still in flight purges again when it ends."""
        self._closed = True
        self._purge(keep=None)

    def _purge(self: Self, keep: str | None) -> None:
        """Delete every transcript this session created except `keep` (the one
        the next turn resumes from), and forget them."""
        self._delete(self._created - {keep})
        self._created = {keep} if keep in self._created else set()

    @staticmethod
    def _delete(session_ids: set[str]) -> None:
        """Delete these transcripts; one already gone is fine. Never raises."""
        failed = 0
        for session_id in sorted(session_ids):
            try:
                delete_session(session_id)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                failed += 1
        if failed:
            # Count only: a session id or path never enters the log (invariant 8).
            _log.warning(
                "model_runtime.sdk.transcript_delete_failed", runtime=RUNTIME_NAME, count=failed
            )

    def options(self: Self, *, mcp_server: Any, fork_id: str) -> ClaudeAgentOptions:
        """The SDK options for one turn (pinned by a unit test); `fork_id` names
        the session this turn forks into.

        No `session_store` and no `CLAUDE_CONFIG_DIR` in `env`, on purpose: see
        the module docstring's Session bullet."""
        return ClaudeAgentOptions(
            system_prompt=self._system_prompt,
            tools=[],
            allowed_tools=[f"{TOOL_PREFIX}*"],
            setting_sources=[],
            strict_mcp_config=True,
            mcp_servers={SERVER_NAME: mcp_server},
            model=self._model,
            resume=self._session_id,
            fork_session=True,
            session_id=fork_id,
            session_store=None,
            env={},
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
        async with self._lock:
            turn = _Turn(model=self._model, meter=meter, clock=clock, cost_basis=self._cost_basis)
            server = create_sdk_mcp_server(
                SERVER_NAME, tools=[_wrap(t, handlers, turn) for t in tools]
            )
            # Known before the CLI writes it, so even a fork whose turn dies
            # before any message reports its id gets deleted.
            fork_id = self._session_id_factory()
            self._created.add(fork_id)
            options = self.options(mcp_server=server, fork_id=fork_id)
            transport = self._transport_factory(options) if self._transport_factory else None
            messages = query(prompt=user_message, options=options, transport=transport)
            completed = False
            try:
                completed = await self._consume(messages, turn)
            finally:
                try:
                    if isinstance(messages, AsyncGenerator):
                        await messages.aclose()
                    turn.flush()
                finally:
                    # Failed and aborted turns wrote a transcript too.
                    self._created |= turn.session_ids
                    if self._closed:
                        self._purge(keep=None)
                    elif not completed or turn.error is not None or turn.session_id is None:
                        # This turn failed: delete its fork now, but keep its ids,
                        # so the next purge retries a file a dying child wrote late.
                        self._delete(({fork_id} | turn.session_ids) - {self._session_id})
            if turn.error is not None:
                raise turn.error
            if not completed or turn.session_id is None:
                raise ClaudeCodeError("Claude Code ended the turn without a result")
            self._session_id = turn.session_id
            # Only the fork the next turn resumes from stays on disk.
            self._purge(keep=None if self._closed else self._session_id)
            _log.info(
                "model_runtime.turn",
                runtime=RUNTIME_NAME,
                input_tokens=turn.input_tokens,
                output_tokens=turn.output_tokens,
            )
            user_turn: dict[str, Any] = {"role": "user", "content": user_message}
            return turn.final_text, [*history, user_turn, *turn.new_messages]

    @staticmethod
    async def _consume(messages: AsyncIterator[Message], turn: _Turn) -> bool:
        """Feed messages to `turn` until the stream ends (True) or the turn aborts (False).

        The reader task only ever waits inside `anext(messages)`, so on abort it is
        cancelled *inside* the SDK's generator chain: the SDK's own `finally` then
        closes the query, which cancels the parked tool call, stops the MCP server
        and closes the transport (ending the Claude Code child process).
        """

        async def _read() -> None:
            async for msg in messages:
                turn.note_session(msg)
                if not turn.abort.is_set():
                    turn.on_message(msg)

        reader = asyncio.ensure_future(_read())
        aborted = asyncio.ensure_future(turn.abort.wait())
        try:
            await asyncio.wait({reader, aborted}, return_when=asyncio.FIRST_COMPLETED)
            if turn.abort.is_set():
                reader.cancel()
                await asyncio.wait({reader})
                return False
            reader.result()  # re-raise a transport or protocol error
            return True
        finally:
            if not reader.done():
                reader.cancel()
                await asyncio.wait({reader})
            aborted.cancel()
            turn.abort.set()
            turn.seen_changed.set()
