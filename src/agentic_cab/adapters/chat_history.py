"""JSONL chat-history writer — the one place chat transcripts are persisted (inv. 7, 8).

Each message goes through `redact(..., names=True)` before it touches disk, so phone
numbers, proper names and address-keyed tool inputs never land in the file. The
caller's in-memory history (what goes back to the model) is left untouched.

Known limit: a raw address typed into free-text prose has no regex shape and is not
redacted (see docs/FOLLOWUPS.md).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agentic_cab.adapters.action_log import redact


def write_chat_history(path: Path, history: Sequence[dict[str, Any]]) -> None:
    """Overwrite *path* with one redacted JSON object per message."""
    lines = (json.dumps(redact(m, names=True), default=str) for m in history)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
