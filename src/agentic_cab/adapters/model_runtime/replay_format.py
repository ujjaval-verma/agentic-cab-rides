"""The model-replay recording format, shared by `RecordingRuntime` and `ReplayRuntime`.

A recording lives in `fixtures/model/<scenario>/` as two files:

- `manifest.json`: what the recording was made against. It pins the model id
  and the sha256 of the system prompt, of the canonical JSON of the tool
  definitions and of the scenario's `user_turns`, so any drift is caught
  before a turn is replayed (`Manifest.drift`, one named message per cause).
  `source` says how it was made: `recorded` (a live model, `make record`) or
  `scripted-seed` (the scripted brains over the fake Claude Code CLI).
- `turns.jsonl`: one `TurnRecord` per user turn. A turn is the user message,
  its steps and the final text. A step is the model calls recorded on the
  meter (`LLMCall`s) followed by the tool calls they asked for, each with its
  input and the JSON result the handler returned.

Recordings are taken at the port boundary: no SDK session id, message id,
config path or transport frame is ever stored, and a channel's y/n decision
never is either (only the model's tool inputs and the results the real
handlers returned).

ID aliasing (`IdAliaser`): ULIDs and sha256 hex digests in tool results (draft,
geocode, option, booking and action ids, option fingerprints) are minted per run,
so they are stored as `@id:N` in first-seen order. Tool inputs and the final
text reuse those aliases, never mint new ones. At replay the map is rebuilt from
the actual results, so fresh ids never make a recording stale.

JSON is written with sorted keys, so re-recording the same run is byte-stable.
Imports `core/` only (invariant 1).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self, cast

from agentic_cab.core.fingerprint import canonical_json
from agentic_cab.core.types import LLMCall

FORMAT_VERSION = 1
MANIFEST_FILE = "manifest.json"
TURNS_FILE = "turns.jsonl"

Source = Literal["recorded", "scripted-seed"]

# One named message per kind of drift; docs/MODEL_REPLAY.md maps each to its cause.
MODEL_PIN_CHANGED = "model pin changed"
SYSTEM_PROMPT_CHANGED = "system prompt changed"
TOOL_SCHEMA_CHANGED = "tool schema changed"
USER_TURNS_CHANGED = "scenario user_turns changed"
FORMAT_VERSION_CHANGED = "recording format version changed"


class ReplayError(Exception):
    """A recording cannot be replayed. Never answered with a live model call."""


class ReplayFixtureMissing(ReplayError):  # noqa: N818 the name states the outcome
    """No recording exists for this scenario."""


class ReplayMismatch(ReplayError):  # noqa: N818 the name states the outcome
    """The recording no longer matches the code or the run replaying it."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tool_defs_sha256(tools: Sequence[Mapping[str, Any]]) -> str:
    return sha256_text(canonical_json([dict(t) for t in tools]))


def user_turns_sha256(user_turns: Sequence[str]) -> str:
    return sha256_text(canonical_json(list(user_turns)))


def to_json_value(value: Any) -> Any:
    """`value` as the model sees it: through JSON, non-JSON values as `str`."""
    return json.loads(json.dumps(value, default=str))


def tool_use_id(turn: int, step: int, index: int) -> str:
    """Deterministic tool-use id for replayed history."""
    return f"toolu_replay_t{turn:02d}s{step:02d}i{index:02d}"


# ---------- manifest ----------


@dataclass(frozen=True)
class Manifest:
    scenario: str
    source: Source
    model: str
    system_prompt_sha256: str
    tool_defs_sha256: str
    user_turns_sha256: str
    turns: int
    format_version: int = FORMAT_VERSION

    @classmethod
    def build(
        cls: type[Self],
        *,
        scenario: str,
        source: Source,
        model: str,
        system_prompt: str,
        tools: Sequence[Mapping[str, Any]],
        user_turns: Sequence[str],
    ) -> Self:
        return cls(
            scenario=scenario,
            source=source,
            model=model,
            system_prompt_sha256=sha256_text(system_prompt),
            tool_defs_sha256=tool_defs_sha256(tools),
            user_turns_sha256=user_turns_sha256(user_turns),
            turns=len(user_turns),
        )

    def drift(
        self: Self,
        *,
        model: str,
        system_prompt: str,
        tools: Sequence[Mapping[str, Any]],
        user_turns: Sequence[str] | None,
    ) -> list[str]:
        """The named reasons this recording no longer matches; empty when it does."""
        reasons: list[str] = []
        if self.format_version != FORMAT_VERSION:
            reasons.append(FORMAT_VERSION_CHANGED)
        if self.model != model:
            reasons.append(MODEL_PIN_CHANGED)
        if self.system_prompt_sha256 != sha256_text(system_prompt):
            reasons.append(SYSTEM_PROMPT_CHANGED)
        if self.tool_defs_sha256 != tool_defs_sha256(tools):
            reasons.append(TOOL_SCHEMA_CHANGED)
        if user_turns is not None and self.user_turns_sha256 != user_turns_sha256(user_turns):
            reasons.append(USER_TURNS_CHANGED)
        return reasons

    def to_json(self: Self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "scenario": self.scenario,
            "source": self.source,
            "model": self.model,
            "system_prompt_sha256": self.system_prompt_sha256,
            "tool_defs_sha256": self.tool_defs_sha256,
            "user_turns_sha256": self.user_turns_sha256,
            "turns": self.turns,
        }

    @classmethod
    def from_json(cls: type[Self], data: Mapping[str, Any]) -> Self:
        source = str(data["source"])
        if source not in ("recorded", "scripted-seed"):
            raise ReplayMismatch(f"unknown recording source: {source}")
        return cls(
            scenario=str(data["scenario"]),
            source=source,
            model=str(data["model"]),
            system_prompt_sha256=str(data["system_prompt_sha256"]),
            tool_defs_sha256=str(data["tool_defs_sha256"]),
            user_turns_sha256=str(data["user_turns_sha256"]),
            turns=int(data["turns"]),
            format_version=int(data["format_version"]),
        )


# ---------- turn records ----------


@dataclass(frozen=True)
class ToolCallRecord:
    """One tool call: the model's input and the handler's JSON result (both aliased)."""

    name: str
    input: dict[str, Any]
    result: Any

    def to_json(self: Self) -> dict[str, Any]:
        return {"name": self.name, "input": self.input, "result": self.result}

    @classmethod
    def from_json(cls: type[Self], data: Mapping[str, Any]) -> Self:
        return cls(name=str(data["name"]), input=dict(data["input"]), result=data["result"])


@dataclass(frozen=True)
class StepRecord:
    """The model calls recorded before these tool calls ran (none for a text-only step)."""

    llm_calls: tuple[LLMCall, ...]
    tool_calls: tuple[ToolCallRecord, ...]

    def to_json(self: Self) -> dict[str, Any]:
        return {
            "llm_calls": [c.model_dump(mode="json") for c in self.llm_calls],
            "tool_calls": [t.to_json() for t in self.tool_calls],
        }

    @classmethod
    def from_json(cls: type[Self], data: Mapping[str, Any]) -> Self:
        return cls(
            llm_calls=tuple(LLMCall.model_validate(c) for c in data["llm_calls"]),
            tool_calls=tuple(ToolCallRecord.from_json(t) for t in data["tool_calls"]),
        )


@dataclass(frozen=True)
class TurnRecord:
    user_message: str
    steps: tuple[StepRecord, ...]
    final_text: str

    def to_json(self: Self) -> dict[str, Any]:
        return {
            "user_message": self.user_message,
            "steps": [s.to_json() for s in self.steps],
            "final_text": self.final_text,
        }

    @classmethod
    def from_json(cls: type[Self], data: Mapping[str, Any]) -> Self:
        return cls(
            user_message=str(data["user_message"]),
            steps=tuple(StepRecord.from_json(s) for s in data["steps"]),
            final_text=str(data["final_text"]),
        )


# ---------- ID aliasing ----------

# A canonical ULID (first char 0-7) or a lowercase sha256 hex digest.
_MINTED = re.compile(r"\b(?:[0-7][0-9A-HJKMNP-TV-Z]{25}|[0-9a-f]{64})\b")
_ALIAS = re.compile(r"@id:(\d+)")


class IdAliaser:
    """Maps per-run ids to `@id:N` (first-seen order) and back."""

    def __init__(self: Self) -> None:
        self._aliases: dict[str, str] = {}
        self._ids: dict[str, str] = {}

    def copy(self: Self) -> IdAliaser:
        other = IdAliaser()
        other._aliases = dict(self._aliases)
        other._ids = dict(self._ids)
        return other

    def alias(self: Self, value: Any) -> Any:
        """Alias every id in `value`, minting aliases for new ones (tool results)."""
        return _map_strings(value, lambda s: _MINTED.sub(self._mint, s))

    def alias_known(self: Self, value: Any) -> Any:
        """Alias only ids already seen (tool inputs, final text); others stay as they are."""
        return _map_strings(value, lambda s: _MINTED.sub(self._known, s))

    def resolve(self: Self, value: Any) -> Any:
        """Replace every `@id:N` with this run's id; an unknown alias is a mismatch."""
        return _map_strings(value, lambda s: _ALIAS.sub(self._lookup, s))

    def _mint(self: Self, match: re.Match[str]) -> str:
        real = match.group(0)
        alias = self._aliases.get(real)
        if alias is None:
            alias = f"@id:{len(self._aliases)}"
            self._aliases[real] = alias
            self._ids[alias] = real
        return alias

    def _known(self: Self, match: re.Match[str]) -> str:
        return self._aliases.get(match.group(0), match.group(0))

    def _lookup(self: Self, match: re.Match[str]) -> str:
        real = self._ids.get(match.group(0))
        if real is None:
            raise ReplayMismatch(f"recording refers to {match.group(0)}, which no result minted")
        return real


def _map_strings(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        items = cast(dict[str, Any], value)
        return {k: _map_strings(v, fn) for k, v in items.items()}
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in cast(list[Any], value)]
    return value


# ---------- files ----------


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def render_recording(manifest: Manifest, turns: Sequence[TurnRecord]) -> tuple[str, str]:
    """The exact text of `manifest.json` and `turns.jsonl`."""
    manifest_text = json.dumps(manifest.to_json(), sort_keys=True, indent=2) + "\n"
    turns_text = "".join(_dumps(t.to_json()) + "\n" for t in turns)
    return manifest_text, turns_text


def write_recording(directory: Path, manifest: Manifest, turns: Sequence[TurnRecord]) -> None:
    manifest_text, turns_text = render_recording(manifest, turns)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MANIFEST_FILE).write_text(manifest_text, encoding="utf-8")
    (directory / TURNS_FILE).write_text(turns_text, encoding="utf-8")


def read_recording(directory: Path) -> tuple[Manifest, list[TurnRecord]]:
    """Load one recording; a missing one raises `ReplayFixtureMissing`."""
    manifest_path = directory / MANIFEST_FILE
    turns_path = directory / TURNS_FILE
    if not manifest_path.is_file() or not turns_path.is_file():
        raise ReplayFixtureMissing(
            f"no model recording for scenario {directory.name!r}: "
            f"run `make record SCENARIO={directory.name}` to record one"
        )
    manifest = Manifest.from_json(json.loads(manifest_path.read_text(encoding="utf-8")))
    turns = [
        TurnRecord.from_json(json.loads(line))
        for line in turns_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return manifest, turns
