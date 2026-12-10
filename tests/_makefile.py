"""Read a Makefile target's recipe, for tests that pin what a target runs."""

from __future__ import annotations

from pathlib import Path

_MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"


def recipe(target: str) -> str:
    """The recipe lines of `target`, stripped and joined with newlines."""
    lines = _MAKEFILE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
    body: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        body.append(line.strip())
    return "\n".join(body)
