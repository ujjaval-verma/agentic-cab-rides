"""scripts/check_secrets.py: token patterns everywhere, PII patterns on model recordings.

Test data that would itself trip a scanner (key shapes, home-directory paths) is
built from pieces, so this file never holds the literal it tests for.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]

_HOME_MAC = "/" + "Users" + "/someone/project/turns.jsonl"
_HOME_LINUX = "/" + "home" + "/someone/project"
_ANTHROPIC_SHAPED = "sk-" + "ant-" + "A1b2C3d4" * 5

# Shaped like a real recording line: coordinates, timestamps, aliases, prices, digests.
_CLEAN_RECORDING = (
    '{"final_text":"Done.","steps":[{"llm_calls":[{"cost_basis":"api_equivalent",'
    '"input_tokens":1010,"latency_ms":1}],"tool_calls":[{"input":{"query":'
    '"Market & Powell, San Francisco"},"name":"geocode_address","result":{"formatted":'
    '"Market St & Powell St, San Francisco, CA 94102","geocode_id":"@id:0","lat":37.7849,'
    '"lng":-122.4074,"expires_at":"2026-05-19T12:03:00+00:00","price_cents":1283,'
    '"fingerprint":"@id:3"}}]}],"user_message":"Book me a ride from 37.7749,-122.4194"}'
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_secrets", ROOT / "scripts" / "check_secrets.py"
    )
    assert spec is not None  # noqa: S101 pytest assertion
    assert spec.loader is not None  # noqa: S101 pytest assertion
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "fixtures" / "model" / "01_happy_path" / "turns.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(text + "\n")
    return path


def _names(hits: list[tuple[int, str, str]]) -> list[str]:
    return [name for _, name, _ in hits]


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ('{"user_message":"mail me at jane.doe@example.com"}', "email"),
        ('{"user_message":"call 415-555-0123 when here"}', "phone"),
        ('{"user_message":"call (415) 555-0123"}', "phone"),
        ('{"user_message":"call +14155550123"}', "phone"),
        ('{"path":"' + _HOME_MAC + '"}', "home_path"),
        ('{"path":"' + _HOME_LINUX + '"}', "home_path"),
    ],
)
def test_fixture_with_pii_fails(tmp_path: Path, text: str, name: str) -> None:
    module = _load()
    path = _fixture(tmp_path, text)
    assert _names(module.scan_file(path)) == [name]  # noqa: S101 pytest assertion
    assert module.main(["check_secrets.py", str(path)]) == 1  # noqa: S101 pytest assertion


def test_clean_recording_passes(tmp_path: Path) -> None:
    module = _load()
    assert module.scan_text(_CLEAN_RECORDING) == []  # noqa: S101 pytest assertion
    assert module.main(["check_secrets.py", str(_fixture(tmp_path, _CLEAN_RECORDING))]) == 0  # noqa: S101 pytest assertion


def test_scan_text_reports_pattern_names_never_the_match() -> None:
    hits = _load().scan_text("a\nreach me: jane.doe@example.com\n")
    assert [(line, name) for line, name, _ in hits] == [(2, "email")]  # noqa: S101 pytest assertion
    assert "jane.doe@example.com" not in hits[0][2]  # noqa: S101 pytest assertion


def test_a_recording_cannot_suppress_a_hit(tmp_path: Path) -> None:
    module = _load()
    text = '{"m":"jane.doe@example.com noqa: secret-scan"}'
    assert _names(module.scan_file(_fixture(tmp_path, text))) == ["email"]  # noqa: S101 pytest assertion


def test_pii_patterns_apply_to_model_recordings_only(tmp_path: Path) -> None:
    module = _load()
    doc = tmp_path / "docs" / "README.md"
    doc.parent.mkdir()
    doc.write_text("Contact: jane.doe@example.com\n")
    assert module.scan_file(doc) == []  # noqa: S101 pytest assertion


def test_token_patterns_still_work_everywhere(tmp_path: Path) -> None:
    module = _load()
    doc = tmp_path / "notes.md"
    doc.write_text(f"key = {_ANTHROPIC_SHAPED}\n")
    assert _names(module.scan_file(doc)) == ["anthropic"]  # noqa: S101 pytest assertion
    assert _names(module.scan_text(f"key = {_ANTHROPIC_SHAPED}")) == ["anthropic"]  # noqa: S101 pytest assertion
    doc.write_text(f"key = {_ANTHROPIC_SHAPED}  # noqa: secret-scan\n")
    assert module.scan_file(doc) == []  # noqa: S101 pytest assertion
