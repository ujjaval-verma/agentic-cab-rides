"""Scripted-agent helpers shared by the cost-ledger unit tests (end-to-end, conservation).

A scripted agent cannot hardcode `geocode_id` / `option_id` / `draft_id` / `booking_id`
— they are minted at runtime — so it reads them back out of the conversation history,
exactly as a real model would. The geocode seed keeps those runs offline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.core.types import AddressRef

SESSION_COST_EMIT_ERROR = "disk full at session close"


class SessionCostFailingLog(JSONLActionLog):
    """A JSONL action log whose `emit` raises for `session_cost` rows only.

    Every other row is written normally, so the session runs as usual up to the
    session-close emit. Patch it over a wiring site's `JSONLActionLog` name.
    """

    def emit(self, row: dict[str, Any]) -> None:
        if row.get("kind") == "session_cost":
            raise OSError(SESSION_COST_EMIT_ERROR)
        super().emit(row)


def tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool_result payload the agent loop appended to history, oldest first."""
    results: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results.append(json.loads(block["content"]))
    return results


def last_tool_result(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the most recent tool_result payload the agent loop appended to history."""
    results = tool_results(messages)
    if not results:
        msg = "scripted agent expected a tool_result in history and found none"
        raise AssertionError(msg)
    return results[-1]


def discover_input(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """discover_options args built from the two geocode results in history."""
    pickup, dropoff = (r["geocode_id"] for r in tool_results(messages))
    return {"pickup_geocode_id": pickup, "dropoff_geocode_id": dropoff}


def seed_geocode_fixtures(fixtures_dir: Path) -> Path:
    """Seed the "A"/"B" stops the scripted agent geocodes, keeping the run offline."""
    cache = GeocodeCache(cache_dir=fixtures_dir)
    for query, formatted, lat, lng in (
        ("A", "Stop A, Testville", 37.7749, -122.4194),
        ("B", "Stop B, Testville", 37.7849, -122.4094),
    ):
        cache.put(
            query,
            AddressRef(
                raw=query,
                formatted=formatted,
                lat=lat,
                lng=lng,
                confidence=0.95,
                provider_metadata={"alternates": []},
            ),
        )
    return fixtures_dir
