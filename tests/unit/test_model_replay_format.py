"""The model-replay recording format: turn records, ID aliasing, manifest hashes, JSON I/O."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_cab.adapters.model_runtime.replay_format import (
    MODEL_PIN_CHANGED,
    SYSTEM_PROMPT_CHANGED,
    TOOL_SCHEMA_CHANGED,
    USER_TURNS_CHANGED,
    IdAliaser,
    Manifest,
    ReplayFixtureMissing,
    ReplayMismatch,
    StepRecord,
    ToolCallRecord,
    TurnRecord,
    read_recording,
    render_recording,
    tool_use_id,
    write_recording,
)
from agentic_cab.core.types import LLMCall

_ULID_A = "01KS5HMK9QJZ8PCJ92B9VM7BRA"
_ULID_B = "01KS5HMK9QJZ8PCJ92B9VM7BRB"
_DIGEST = "ab" * 32
_TOOLS = [{"name": "geocode_address", "description": "d", "input_schema": {"type": "object"}}]


def _call(input_tokens: int = 100) -> LLMCall:
    return LLMCall(
        provider="claude-agent-sdk",
        model="m",
        input_tokens=input_tokens,
        output_tokens=20,
        cost_microcents=7,
        latency_ms=1,
        cost_basis="api_equivalent",
    )


def _turn() -> TurnRecord:
    return TurnRecord(
        user_message="Book me a ride",
        steps=(
            StepRecord(
                llm_calls=(_call(),),
                tool_calls=(
                    ToolCallRecord(
                        name="geocode_address", input={"query": "x"}, result={"geocode_id": "@id:0"}
                    ),
                ),
            ),
            StepRecord(llm_calls=(_call(200),), tool_calls=()),
        ),
        final_text="Here you go.",
    )


def _manifest(**overrides: object) -> Manifest:
    kwargs: dict[str, object] = {
        "scenario": "01_happy_path",
        "source": "scripted-seed",
        "model": "m",
        "system_prompt": "sys",
        "tools": _TOOLS,
        "user_turns": ["Book me a ride"],
    }
    kwargs.update(overrides)
    return Manifest.build(**kwargs)  # type: ignore[arg-type]


def test_turn_round_trips_through_json() -> None:
    turn = _turn()
    assert TurnRecord.from_json(json.loads(json.dumps(turn.to_json()))) == turn  # noqa: S101 pytest assertion


def test_recording_round_trips_through_files(tmp_path: Path) -> None:
    manifest = _manifest()
    write_recording(tmp_path / "01_happy_path", manifest, [_turn()])
    assert read_recording(tmp_path / "01_happy_path") == (manifest, [_turn()])  # noqa: S101 pytest assertion


def test_rendered_recording_is_sorted_and_stable() -> None:
    manifest_text, turns_text = render_recording(_manifest(), [_turn()])
    assert manifest_text == render_recording(_manifest(), [_turn()])[0]  # noqa: S101 pytest assertion
    assert manifest_text.endswith("\n")  # noqa: S101 pytest assertion
    assert turns_text.endswith("\n")  # noqa: S101 pytest assertion
    line = turns_text.splitlines()[0]
    assert line == json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"))  # noqa: S101 pytest assertion


def test_missing_recording_names_the_record_command(tmp_path: Path) -> None:
    with pytest.raises(ReplayFixtureMissing, match=r"make record SCENARIO=07_x"):
        read_recording(tmp_path / "07_x")


def test_results_get_aliases_in_first_seen_order_and_inputs_reuse_them() -> None:
    aliaser = IdAliaser()
    result = aliaser.alias({"draft_id": _ULID_A, "nested": [_ULID_B, _ULID_A], "fp": _DIGEST})
    assert result == {"draft_id": "@id:0", "nested": ["@id:1", "@id:0"], "fp": "@id:2"}  # noqa: S101 pytest assertion
    assert aliaser.alias_known({"draft_id": _ULID_B, "other": "plain"}) == {  # noqa: S101 pytest assertion
        "draft_id": "@id:1",
        "other": "plain",
    }


def test_inputs_never_mint_aliases() -> None:
    aliaser = IdAliaser()
    assert aliaser.alias_known({"draft_id": _ULID_A}) == {"draft_id": _ULID_A}  # noqa: S101 pytest assertion
    assert aliaser.alias({"x": _ULID_B}) == {"x": "@id:0"}  # noqa: S101 pytest assertion


def test_ids_embedded_in_text_are_aliased() -> None:
    aliaser = IdAliaser()
    assert aliaser.alias(f"draft {_ULID_A} expired") == "draft @id:0 expired"  # noqa: S101 pytest assertion


def test_resolve_maps_aliases_back_to_this_runs_ids() -> None:
    recorded = IdAliaser()
    recorded.alias({"draft_id": _ULID_A})
    replayed = IdAliaser()
    replayed.alias({"draft_id": _ULID_B})
    assert replayed.resolve({"draft_id": "@id:0"}) == {"draft_id": _ULID_B}  # noqa: S101 pytest assertion
    with pytest.raises(ReplayMismatch, match="@id:5"):
        replayed.resolve("@id:5")


def test_tool_use_ids_are_deterministic() -> None:
    assert tool_use_id(1, 2, 3) == tool_use_id(1, 2, 3)  # noqa: S101 pytest assertion
    assert tool_use_id(1, 2, 3) != tool_use_id(1, 2, 4)  # noqa: S101 pytest assertion


def test_manifest_hashes_change_with_prompt_tools_model_and_turns() -> None:
    base = _manifest()
    assert base.drift(model="m", system_prompt="sys", tools=_TOOLS, user_turns=None) == []  # noqa: S101 pytest assertion
    assert _manifest(system_prompt="other").system_prompt_sha256 != base.system_prompt_sha256  # noqa: S101 pytest assertion
    other_tools = [{**_TOOLS[0], "description": "changed"}]
    assert _manifest(tools=other_tools).tool_defs_sha256 != base.tool_defs_sha256  # noqa: S101 pytest assertion
    assert _manifest(user_turns=["x"]).user_turns_sha256 != base.user_turns_sha256  # noqa: S101 pytest assertion
    drift = base.drift(model="m2", system_prompt="new", tools=other_tools, user_turns=["x"])
    assert drift == [  # noqa: S101 pytest assertion
        MODEL_PIN_CHANGED,
        SYSTEM_PROMPT_CHANGED,
        TOOL_SCHEMA_CHANGED,
        USER_TURNS_CHANGED,
    ]


def test_manifest_round_trips() -> None:
    manifest = _manifest()
    assert Manifest.from_json(manifest.to_json()) == manifest  # noqa: S101 pytest assertion
    assert manifest.to_json()["source"] == "scripted-seed"  # noqa: S101 pytest assertion
