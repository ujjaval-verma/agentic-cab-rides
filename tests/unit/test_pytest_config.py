"""Pin the token-lean pytest defaults so they cannot regress silently."""

from __future__ import annotations

import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_LEAN_FLAGS = ("-q", "--tb=short", "--disable-warnings", "--strict-markers", "--strict-config")


def _pytest_options() -> dict[str, object]:
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["tool"]["pytest"]["ini_options"]


def test_pytest_addopts_are_token_lean() -> None:
    addopts = _pytest_options()["addopts"]
    assert isinstance(addopts, list)  # noqa: S101 pytest assertion
    missing = [flag for flag in _LEAN_FLAGS if flag not in addopts]
    assert not missing  # noqa: S101 pytest assertion
