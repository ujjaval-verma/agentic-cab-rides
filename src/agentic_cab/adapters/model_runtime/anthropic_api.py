"""`ModelRuntime` on the Anthropic API: the tool-use loop over `AsyncAnthropic`.

Selected by `AGENTIC_CAB_MODEL_RUNTIME=api`; needs `ANTHROPIC_API_KEY`. Every
model call is awaited, so a turn never blocks the event loop the web serves on.
No retries (FOLLOWUPS). `model` and `system_prompt` arrive from the composition
root, so this adapter imports nothing from `agent/` (invariant 1).

Invariant 9: the model is the pinned `core/constants.py::MODEL_ID`, and no
`temperature` is sent (`claude-opus-4-7` rejects it).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Self

import structlog
from anthropic import AsyncAnthropic

from agentic_cab.core.ports import Clock, CostMeter, ToolCallable
from agentic_cab.core.pricing import price_call
from agentic_cab.core.types import LLMCall

log = structlog.get_logger(__name__)

RUNTIME_NAME = "api"
_PROVIDER = "anthropic"


class AnthropicApiRuntime:
    """One user turn = model calls until a non-`tool_use` reply; one `LLMCall` per call."""

    def __init__(
        self: Self,
        client: AsyncAnthropic,
        *,
        model: str,
        system_prompt: str,
        max_tokens: int,
    ) -> None:
        self._client = client
        self._model = model
        self._system_prompt = system_prompt
        self._max_tokens = max_tokens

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
        """Run one user turn until the model returns a final text response.

        Returns (final_assistant_text, new_history).
        """
        history = [*history, {"role": "user", "content": user_message}]
        turn_input_tokens = 0
        while True:
            start_ns = clock.monotonic_ns()
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=self._max_tokens,
                system=self._system_prompt,
                tools=tools,  # type: ignore[arg-type]
                messages=history,  # type: ignore[arg-type]
            )
            end_ns = clock.monotonic_ns()

            usage = response.usage
            input_tokens = usage.input_tokens
            output_tokens = usage.output_tokens
            # Cache fields are not present on every SDK version, and when present may
            # be `int | None` — read defensively so a `None` never reaches StrictInt.
            cache_read: int = getattr(usage, "cache_read_input_tokens", 0) or 0
            cache_creation: int = getattr(usage, "cache_creation_input_tokens", 0) or 0
            turn_input_tokens += input_tokens + cache_read + cache_creation

            # Record BEFORE the stop_reason branch so every iteration is captured —
            # including the final, non-tool_use response of the turn.
            meter.record(
                LLMCall(
                    provider=_PROVIDER,
                    model=self._model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_input_tokens=cache_read,
                    cache_creation_input_tokens=cache_creation,
                    cost_microcents=price_call(
                        model=self._model,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_input_tokens=cache_read,
                        cache_creation_input_tokens=cache_creation,
                    ),
                    latency_ms=(end_ns - start_ns) // 1_000_000,
                )
            )

            content: list[dict[str, Any]] = [b.model_dump() for b in response.content]
            history.append({"role": "assistant", "content": content})
            if response.stop_reason == "tool_use":
                tool_results: list[dict[str, Any]] = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    args: dict[str, Any] = dict(block.input)  # type: ignore[arg-type]
                    result = await handlers[block.name](args)
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": json.dumps(result, default=str),
                        }
                    )
                history.append({"role": "user", "content": tool_results})
                continue

            log.info("model_runtime.turn", runtime=RUNTIME_NAME, input_tokens=turn_input_tokens)
            text = "".join(b.text for b in response.content if b.type == "text")
            return text, history
