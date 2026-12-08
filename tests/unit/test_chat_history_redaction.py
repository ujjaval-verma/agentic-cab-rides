"""Chat history passes through redact() for phones and names before persistence (inv. 8)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from agentic_cab.adapters.chat_history import write_chat_history
from tests._model_fakes import api_runtimes

_NAME = "Sarah Smith"
_PHONE = "555-123-4567"
_RESULT_PHONE = "(555) 987-6543"
_RAW_ADDRESS = "742 Evergreen Terrace, Springfield"


def _history() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": f"Hi, I'm {_NAME}, call me on {_PHONE} when the cab is near."},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": f"Sure {_NAME}, finding rides now."},
                {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "discover_options",
                    "input": {
                        "pickup_address": _RAW_ADDRESS,
                        "pickup_lat": 37.7749,
                        "pickup_lng": -122.4194,
                    },
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_01",
                    "content": json.dumps({"driver_phone": _RESULT_PHONE, "eta_min": 4}),
                }
            ],
        },
    ]


def test_write_chat_history_redacts_phone_and_names(tmp_path: Path) -> None:
    history = _history()
    before = copy.deepcopy(history)
    path = tmp_path / "S.chat.jsonl"

    write_chat_history(path, history)

    text = path.read_text()
    for leaked in (_NAME, _PHONE, _RESULT_PHONE, _RAW_ADDRESS):
        assert leaked not in text, f"{leaked!r} persisted to chat history"  # noqa: S101 pytest assertion
    assert "[redacted-name]" in text  # noqa: S101 pytest assertion
    assert "[redacted-phone]" in text  # noqa: S101 pytest assertion

    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert [m["role"] for m in lines] == ["user", "assistant", "user"]  # noqa: S101 pytest assertion
    text_block, tool_use = lines[1]["content"]
    assert text_block["type"] == "text"  # noqa: S101 pytest assertion
    assert tool_use["type"] == "tool_use"  # noqa: S101 pytest assertion
    assert tool_use["id"] == "toolu_01"  # noqa: S101 pytest assertion
    assert tool_use["name"] == "discover_options"  # noqa: S101 pytest assertion
    assert tool_use["input"]["pickup_lat"] == 37.7749  # noqa: S101 pytest assertion
    assert tool_use["input"]["pickup_address"] == "[redacted-address]"  # noqa: S101 pytest assertion
    assert lines[2]["content"][0]["tool_use_id"] == "toolu_01"  # noqa: S101 pytest assertion

    assert history == before, "write_chat_history must not mutate the live history"  # noqa: S101 pytest assertion


def _usage() -> MagicMock:
    usage = MagicMock()
    usage.input_tokens = 100
    usage.output_tokens = 20
    usage.cache_read_input_tokens = 0
    usage.cache_creation_input_tokens = 0
    return usage


@pytest.mark.asyncio
async def test_repl_turn_persists_redacted_chat(tmp_path: Path) -> None:
    """A REPL turn writes the chat log through redact(names=True)."""
    from rich.console import Console

    from agentic_cab.adapters.clock import FrozenClock
    from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
    from agentic_cab.composition import run_repl

    inputs = iter([f"I'm {_NAME}, my number is {_PHONE}.", "/quit"])

    block = MagicMock()
    block.type = "text"
    block.text = f"Thanks {_NAME}."
    block.model_dump.return_value = {"type": "text", "text": f"Thanks {_NAME}."}
    response = MagicMock()
    response.stop_reason = "end_turn"
    response.content = [block]
    response.usage = _usage()
    client = MagicMock()
    client.messages.create.return_value = response

    clock = FrozenClock(start=datetime(2026, 5, 20, 9, 0, tzinfo=UTC))
    with patch("agentic_cab.composition.build_model_runtimes", return_value=api_runtimes(client)):
        await run_repl(
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            geocode_fixtures_dir=tmp_path / "geocode",
            console=Console(force_terminal=False, no_color=True),
            input_source=lambda: next(inputs, None),
            channel=ScriptedConfirmationChannel(script=[], clock=clock),
        )

    chat_files = list((tmp_path / "logs").glob("*.chat.jsonl"))
    assert len(chat_files) == 1  # noqa: S101 pytest assertion
    text = chat_files[0].read_text()
    assert _NAME not in text  # noqa: S101 pytest assertion
    assert _PHONE not in text  # noqa: S101 pytest assertion
    assert "[redacted-name]" in text  # noqa: S101 pytest assertion
    assert "[redacted-phone]" in text  # noqa: S101 pytest assertion
