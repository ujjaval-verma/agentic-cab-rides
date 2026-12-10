"""`ModelRuntime` over the Anthropic Messages API (`AsyncAnthropic`). No retries (FOLLOWUPS).

The tool-use loop: call the model, record the call on the meter, run each
requested tool through its catalog handler, feed the results back, until the
model answers with text. Every model call is awaited, so a turn never blocks
the event loop it runs on.

Tool exceptions follow the port's contract: a raising handler propagates out of
`run_turn` unchanged, the remaining `tool_use` blocks of that response are
skipped, the model is not called again and no history is returned.

Invariant 9: `temperature` is not sent (the pinned extended-thinking model
rejects it); determinism comes from `FrozenClock` and seeded RNG in scenarios.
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

_log = structlog.get_logger(__name__)

RUNTIME_NAME = "api"
PROVIDER = "anthropic"


class AnthropicApiRuntime:
    """One app's (or one session's) Anthropic API runtime over a shared async client."""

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

    def close(self: Self) -> None:
        """Nothing session-scoped to release: the history is the caller's and the
        shared client is closed by its owner (`ModelRuntimes.aclose`)."""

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
        """Run one user turn until the model returns a final text response."""
        history = [*history, {"role": "user", "content": user_message}]
        input_total = 0
        output_total = 0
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
            # be `int | None`; read defensively so a `None` never reaches StrictInt.
            cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
            cache_creation = getattr(usage, "cache_creation_input_tokens", 0) or 0
            input_total += input_tokens
            output_total += output_tokens

            # Record BEFORE the stop_reason branch so every model call is captured,
            # including the final, non-tool_use response of the turn.
            meter.record(
                LLMCall(
                    provider=PROVIDER,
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
                    cost_basis="billed",
                )
            )

            content_dumps: list[dict[str, Any]] = [b.model_dump() for b in response.content]
            if response.stop_reason == "tool_use":
                history.append({"role": "assistant", "content": content_dumps})
                tool_results: list[dict[str, Any]] = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    # A raise here ends the turn (the port's tool-exception contract).
                    result = await handlers[block.name](dict(block.input))
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": json.dumps(result, default=str),
                        }
                    )
                history.append({"role": "user", "content": tool_results})
                continue

            text = "".join(b.text for b in response.content if b.type == "text")
            history.append({"role": "assistant", "content": content_dumps})
            _log.info(
                "model_runtime.turn",
                runtime=RUNTIME_NAME,
                input_tokens=input_total,
                output_tokens=output_total,
            )
            return text, history
