"""docs/MODEL_REPLAY.md says when to re-record, and names the error each trigger raises."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentic_cab.adapters.model_runtime.replay_format import (
    MODEL_PIN_CHANGED,
    SYSTEM_PROMPT_CHANGED,
    TOOL_SCHEMA_CHANGED,
    USER_TURNS_CHANGED,
)

_ROOT = Path(__file__).resolve().parents[2]
_DOC = _ROOT / "docs" / "MODEL_REPLAY.md"


def _text() -> str:
    return _DOC.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("trigger", "message"),
    [
        ("model pin change", MODEL_PIN_CHANGED),
        ("system prompt change", SYSTEM_PROMPT_CHANGED),
        ("tool schema change", TOOL_SCHEMA_CHANGED),
        ("scenario change", USER_TURNS_CHANGED),
    ],
)
def test_doc_names_each_re_record_trigger_and_its_mismatch(trigger: str, message: str) -> None:
    text = _text().lower()
    assert trigger in text  # noqa: S101 pytest assertion
    assert message in _text()  # noqa: S101 pytest assertion


def test_doc_covers_format_aliasing_record_command_and_seeds() -> None:
    text = _text()
    for phrase in (
        "make record SCENARIO=",
        "@id:",
        "manifest.json",
        "turns.jsonl",
        "scripted-seed",
        "ReplayFixtureMissing",
        "ReplayMismatch",
        "check_secrets.py",
    ):
        assert phrase in text, phrase  # noqa: S101 pytest assertion


def test_architecture_and_followups_link_the_doc() -> None:
    for doc in ("ARCHITECTURE.md", "FOLLOWUPS.md"):
        assert "MODEL_REPLAY.md" in (_ROOT / "docs" / doc).read_text(encoding="utf-8"), doc  # noqa: S101 pytest assertion
