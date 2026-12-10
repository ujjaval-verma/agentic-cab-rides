"""Pin the token-lean pytest defaults so they cannot regress silently."""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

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


def _recipe(target: str) -> str:
    lines = (_ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
    body: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        body.append(line.strip())
    return "\n".join(body)


def test_make_test_fast_uses_lean_output() -> None:
    recipe = _recipe("test-fast")
    assert "--lean" in recipe  # noqa: S101 pytest assertion
    assert '-m "not scenario and not slow"' in recipe  # noqa: S101 pytest assertion


def test_make_test_scenarios_runs_only_what_test_fast_leaves_out() -> None:
    """CI runs `make verify` (so `test-fast`) and then `make test-scenarios`: together
    they cover tests/scenarios exactly once, the unmarked replay suite in `test-fast`."""
    recipe = _recipe("test-scenarios")
    assert "pytest" in recipe  # noqa: S101 pytest assertion
    assert "tests/scenarios" in recipe  # noqa: S101 pytest assertion
    assert '-m "scenario or slow"' in recipe  # noqa: S101 pytest assertion


def test_ci_runs_the_offline_scenarios() -> None:
    workflow = yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    runs = [s.get("run", "") for s in workflow["jobs"]["verify"]["steps"]]
    assert "make test-scenarios" in runs  # noqa: S101 pytest assertion


def test_scenario_marker_says_offline_replay() -> None:
    markers = _pytest_options()["markers"]
    assert isinstance(markers, list)  # noqa: S101 pytest assertion
    scenario = next(m for m in markers if m.startswith("scenario:"))
    assert "offline replay" in scenario  # noqa: S101 pytest assertion


def test_verify_still_runs_test_fast() -> None:
    header = next(
        line
        for line in (_ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
        if line.startswith("verify:")
    )
    assert "test-fast" in header  # noqa: S101 pytest assertion
