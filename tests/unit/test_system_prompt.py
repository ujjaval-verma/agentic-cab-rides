"""SYSTEM_PROMPT steers the model to pass geocode ids, not address text, to discover."""

from __future__ import annotations

from agentic_cab.agent.system_prompt import SYSTEM_PROMPT

_FLAT = " ".join(SYSTEM_PROMPT.split())


def test_prompt_says_pass_geocode_id_to_discover_options() -> None:
    assert "geocode_id" in _FLAT  # noqa: S101 pytest assertion
    assert "pass each stop's geocode_id to discover_options" in _FLAT  # noqa: S101 pytest assertion
    assert "never address text or coordinates" in _FLAT  # noqa: S101 pytest assertion


def test_prompt_says_regeocode_on_unknown_geocode_id() -> None:
    assert "UnknownGeocodeId" in _FLAT  # noqa: S101 pytest assertion
    assert "call geocode_address again" in _FLAT  # noqa: S101 pytest assertion


def test_geocode_tool_line_lists_geocode_id() -> None:
    line = next(
        ln for ln in SYSTEM_PROMPT.splitlines() if ln.strip().startswith("- geocode_address:")
    )
    assert "geocode_id" in line  # noqa: S101 pytest assertion


def test_old_lat_lng_wording_is_gone() -> None:
    assert "convert them to lat/lng first" not in _FLAT  # noqa: S101 pytest assertion
    assert "requires lat/lng" not in _FLAT  # noqa: S101 pytest assertion
