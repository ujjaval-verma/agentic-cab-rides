"""`FakeClaudeCli`: plays the Claude Code CLI side of the SDK's stream-json protocol.

It subclasses the SDK's public `claude_agent_sdk.Transport`, so a
`ClaudeAgentSdkRuntime(transport_factory=FakeClaudeCli.factory(brain))` runs the
**real** `query()` control loop, the real SDK MCP bridge and the real
`create_sdk_mcp_server` `run_tool` (its jsonschema check and its
exception-to-`isError` mapping included). Only the CLI is fake:

1. it answers the SDK's `initialize` control request;
2. it reads the user prompt, writes the session transcript when
   `CliLog.config_dir` is set (a resumed session's content first, as a fork
   does) and emits the init `system` frame carrying its `session_id` (the
   pinned `options.session_id` when set, as `--session-id` does); a CLI listed
   in `CliLog.fail_before_init` instead ends its stream with an error here;
3. it runs the MCP handshake (`initialize`, `notifications/initialized`) and a
   `tools/list` against server `cab` through `mcp_message` control requests;
4. for each scripted step of the `ScriptedBrain` it emits the assistant
   message (one frame per content block, a leading `thinking` block first
   when the step sets one, all with the same `message_id` and usage, as
   Claude Code does; `CliLog.placeholder_output_tokens` swaps each frame's
   output tokens for a placeholder), then for each tool call sends a
   `tools/call` and waits for its `control_response`, and emits the matching
   `user` `tool_result` frame;
5. it ends with a `result` frame carrying its `session_id` and the turn's real
   input and output token totals (the sums over the steps' usage).

No subprocess, no network, no login.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mcp.types
from claude_agent_sdk import ClaudeAgentOptions, Transport

from agentic_cab.core.constants import MODEL_ID
from tests._model_fakes import ScriptedBrain, Step, message_id, tool_use_id

_PREFIX = "mcp__cab__"
_PROJECT = "-fake-project"
_END = object()


class FakeCliCrashError(RuntimeError):
    """The fake CLI's stream ended with a protocol error (see `CliLog.fail_before_init`)."""


@dataclass
class CliLog:
    """What every `FakeClaudeCli` built by one factory saw, across turns."""

    instances: list[FakeClaudeCli] = field(default_factory=list)
    options: list[ClaudeAgentOptions] = field(default_factory=list)
    session_counter: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    # When set, each CLI writes its session transcript under here, as Claude Code
    # does under its config dir (`CLAUDE_CONFIG_DIR` or `~/.claude`).
    config_dir: Path | None = None
    # Indexes (into `instances`) of CLIs that die right after writing their
    # transcript, before the init frame reports their session id.
    fail_before_init: set[int] = field(default_factory=set[int])
    # When set, every assistant frame reports this many output tokens instead of
    # the step's real count (Claude Code's streamed per-message usage is a
    # placeholder); the result frame still carries the real totals.
    placeholder_output_tokens: int | None = None

    def transcript(self, session_id: str) -> Path | None:
        if self.config_dir is None:
            return None
        return self.config_dir / "projects" / _PROJECT / f"{session_id}.jsonl"


class FakeClaudeCli(Transport):
    def __init__(
        self,
        options: ClaudeAgentOptions,
        brain: ScriptedBrain,
        *,
        log: CliLog | None = None,
    ) -> None:
        self.options = options
        self.brain = brain
        self.log = log or CliLog()
        # The pinned id (`--session-id`) when given, else a UUID as Claude Code's
        # are (deterministic: invariant 9).
        self.index = len(self.log.instances)
        self.session_id = options.session_id or str(uuid.UUID(int=next(self.log.session_counter)))
        self.connected = False
        self.closed = False
        self.input_ended = False
        self.listed_tools: list[str] = []
        # JSON-RPC ids of `tools/call` requests sent, and of those answered.
        self.tool_calls_sent: list[tuple[str, int]] = []
        self.tool_calls_answered: list[int] = []
        self.received: list[dict[str, Any]] = []
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._input_ended = asyncio.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._req_ids = itertools.count(1)
        self._rpc_ids = itertools.count(0)
        self._script: asyncio.Task[None] | None = None
        self.log.instances.append(self)
        self.log.options.append(options)

    @classmethod
    def factory(
        cls, brain: ScriptedBrain, log: CliLog | None = None
    ) -> Callable[[ClaudeAgentOptions], FakeClaudeCli]:
        shared = log or CliLog()

        def _make(options: ClaudeAgentOptions) -> FakeClaudeCli:
            return cls(options, brain, log=shared)

        _make.log = shared  # type: ignore[attr-defined]
        return _make

    # ---------- Transport ----------

    async def connect(self) -> None:
        self.connected = True

    def is_ready(self) -> bool:
        return self.connected and not self.closed

    async def end_input(self) -> None:
        self.input_ended = True
        self._input_ended.set()

    async def close(self) -> None:
        self.closed = True
        if self._script is not None and not self._script.done():
            self._script.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait({self._script}, timeout=1)
        self._out.put_nowait(_END)

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            if line.strip():
                self._on_frame(json.loads(line))

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            item = await self._out.get()
            if item is _END:
                return
            if isinstance(item, FakeCliCrashError):
                raise item
            yield item

    # ---------- the CLI side ----------

    def _emit(self, frame: dict[str, Any]) -> None:
        self._out.put_nowait(frame)

    def _on_frame(self, frame: dict[str, Any]) -> None:
        self.received.append(frame)
        kind = frame.get("type")
        if kind == "control_request":
            # The SDK's own requests (initialize): acknowledge them.
            self._emit(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": frame["request_id"],
                        "response": {},
                    },
                }
            )
        elif kind == "control_response":
            response = frame["response"]
            future = self._pending.pop(response["request_id"], None)
            if future is not None and not future.done():
                future.set_result(response)
        elif kind == "user":
            prompt = frame["message"]["content"]
            self._write_transcript(prompt)
            if self.index in self.log.fail_before_init:
                self._out.put_nowait(FakeCliCrashError("CLI died before its init frame"))
                return
            self._emit(
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": self.session_id,
                    "model": MODEL_ID,
                    "tools": [],
                }
            )
            self._script = asyncio.ensure_future(self._run(prompt))

    def _write_transcript(self, prompt: str) -> None:
        """Write this session's transcript: with `resume`, the prior session's
        content first (a fork copies the conversation), then the raw prompt."""
        path = self.log.transcript(self.session_id)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        prior = self.log.transcript(self.options.resume) if self.options.resume else None
        content = prior.read_text() if prior is not None and prior.exists() else ""
        line = json.dumps({"type": "user", "sessionId": self.session_id, "content": prompt})
        path.write_text(content + line + "\n")

    async def _mcp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one JSON-RPC request to server `cab`; return its JSON-RPC response."""
        rpc_id = next(self._rpc_ids)
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
        if params is not None:
            message["params"] = params
        response = await self._control_mcp(message)
        if method == "tools/call":
            self.tool_calls_answered.append(rpc_id)
        return response

    async def _control_mcp(self, message: dict[str, Any]) -> dict[str, Any]:
        request_id = f"cli_req_{next(self._req_ids)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        if message.get("method") == "tools/call":
            self.tool_calls_sent.append((message["params"]["name"], message["id"]))
        self._emit(
            {
                "type": "control_request",
                "request_id": request_id,
                "request": {"subtype": "mcp_message", "server_name": "cab", "message": message},
            }
        )
        response = await future
        if response.get("subtype") == "error":
            raise RuntimeError(response.get("error", "control error"))
        return response["response"]["mcp_response"]

    async def _handshake(self) -> None:
        await self._mcp(
            "initialize",
            {
                "protocolVersion": mcp.types.LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "fake-claude-cli", "version": "0"},
            },
        )
        await self._control_mcp({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = await self._mcp("tools/list", {})
        self.listed_tools = [t["name"] for t in listed["result"]["tools"]]

    def _assistant_frames(self, step: Step, turn: int, step_no: int) -> list[dict[str, Any]]:
        usage = {
            "input_tokens": step.usage.input_tokens,
            "output_tokens": step.usage.output_tokens,
            "cache_read_input_tokens": step.usage.cache_read_input_tokens,
            "cache_creation_input_tokens": step.usage.cache_creation_input_tokens,
        }
        if step.tool_calls:
            blocks: list[dict[str, Any]] = [
                {
                    "type": "tool_use",
                    "id": tool_use_id(turn, step_no, i),
                    "name": _PREFIX + tc.name,
                    "input": tc.input,
                }
                for i, tc in enumerate(step.tool_calls)
            ]
            stop_reason = "tool_use"
        else:
            blocks = [{"type": "text", "text": step.text}]
            stop_reason = "end_turn"
        if self.log.placeholder_output_tokens is not None:
            usage["output_tokens"] = self.log.placeholder_output_tokens
        if step.thinking:
            blocks.insert(0, {"type": "thinking", "thinking": step.thinking, "signature": "sig"})
        return [
            {
                "type": "assistant",
                "message": {
                    "id": message_id(turn, step_no),
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL_ID,
                    "content": [block],
                    "stop_reason": stop_reason,
                    "usage": usage,
                },
                "parent_tool_use_id": None,
                "session_id": self.session_id,
            }
            for block in blocks
        ]

    async def _run(self, prompt: str) -> None:
        await self._handshake()
        self.brain.begin_turn(prompt)
        total_input = total_output = 0
        while True:
            turn, step_no = self.brain.turn_index, self.brain.step_index
            step = self.brain.next_step()
            total_input += step.usage.input_tokens
            total_output += step.usage.output_tokens
            for frame in self._assistant_frames(step, turn, step_no):
                self._emit(frame)
            if not step.tool_calls:
                break
            for i, tc in enumerate(step.tool_calls):
                response = await self._mcp("tools/call", {"name": tc.name, "arguments": tc.input})
                result = response.get("result", {})
                text = "".join(
                    c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"
                )
                is_error = bool(result.get("isError")) or "error" in response
                self._emit(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tool_use_id(turn, step_no, i),
                                    "content": [{"type": "text", "text": text}],
                                    "is_error": is_error,
                                }
                            ],
                        },
                        "parent_tool_use_id": None,
                        "session_id": self.session_id,
                    }
                )
                # An error result goes back to the model too; the brain sees its text.
                self.brain.add_result(tc.name, text)
        self._emit(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 1,
                "session_id": self.session_id,
                "result": step.text,
                "usage": {"input_tokens": total_input, "output_tokens": total_output},
            }
        )
        # Claude Code exits once its stdin closes after the result.
        await self._input_ended.wait()
        self._out.put_nowait(_END)
