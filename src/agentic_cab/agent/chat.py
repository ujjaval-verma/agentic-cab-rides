"""Interactive REPL loop for the agentic cab-booking agent.

This module is the CLI rendering layer: it reads user input, drives one agent
turn per line and renders the reply with Rich. Everything it needs arrives
injected; the dependencies are built in `agentic_cab.composition` (`run_repl`),
so the agent layer imports no adapter (invariant 1).

Invariants: 11 (a fresh ULID `turn_id` per user turn), 14 (Rich console writes
are fine here — this IS the CLI rendering layer).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
from rich.console import Console
from rich.panel import Panel

from agentic_cab.agent.loop import ToolHandler, run_turn
from agentic_cab.core.ids import new_turn_id
from agentic_cab.core.ports import Clock, CostMeter, ModelRuntime

_log = structlog.get_logger(__name__)

InputSource = Callable[[], str | None]
# Writes the chat history for one session to its path (redacted on the way to disk).
PersistHistory = Callable[[Path, list[dict[str, Any]]], None]


def _cli_input_source(console: Console) -> InputSource:
    """Return a callable that prompts the user for input, returning None on EOF."""

    def _read() -> str | None:
        try:
            return console.input("[bold green]>>> [/bold green]")
        except EOFError:
            return None

    return _read


async def repl_loop(
    *,
    runtime: ModelRuntime,
    handlers: dict[str, ToolHandler],
    tools: list[dict[str, Any]],
    console: Console,
    input_source: InputSource | None,
    session_id: str,
    turn_id_ref: list[str],
    chat_log_path: Path,
    persist_history: PersistHistory,
    meter: CostMeter,
    clock: Clock,
) -> None:
    """Core REPL loop — shared between interactive and scripted modes.

    `input_source=None` prompts on `console`. `runtime` is this session's
    `ModelRuntime`; a turn that raises leaves `history` as it was.
    """
    read_input = input_source or _cli_input_source(console)
    history: list[dict[str, Any]] = []

    console.print(
        Panel(
            "Agentic Cab Rides — type your request or [bold]/exit[/bold] to leave.",
            title="[cyan]agent[/cyan]",
            border_style="cyan",
        )
    )

    while True:
        user_input = read_input()
        if user_input is None:
            # EOF / Ctrl-D
            console.print("\n[dim]Goodbye.[/dim]")
            break
        user_input = user_input.strip()
        if not user_input:
            continue
        if user_input in {"/exit", "/quit"}:
            console.print("[dim]Goodbye.[/dim]")
            break

        # New turn — refresh turn_id in the shared ref before handlers run.
        turn_id_ref[0] = new_turn_id()
        _log.info("repl.turn", session_id=session_id, turn_id=turn_id_ref[0])

        try:
            text, history = await run_turn(
                runtime,
                user_message=user_input,
                history=history,
                tools=tools,
                handlers=handlers,
                meter=meter,
                clock=clock,
            )
        except Exception as exc:
            _log.exception("repl.turn.error", exc=exc)
            console.print(f"[red]Error:[/red] {exc}")
            continue

        console.print(Panel(text, title="[cyan]agent[/cyan]", border_style="cyan"))

        # Persist chat history after each turn so a crash mid-session
        # preserves everything up to the last completed turn. Redacted on the
        # way to disk only; `history` (sent back to the model) stays intact.
        persist_history(chat_log_path, history)
