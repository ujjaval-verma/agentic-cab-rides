"""Top-level pytest fixtures shared across unit/, contract/, and scenarios/.

Keep this file minimal: fixtures here apply repo-wide, so anything narrower
belongs in a nested conftest.py (see tests/contract/conftest.py).
"""

from __future__ import annotations

import pytest

from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.core.ports import CostMeter

_RUNTIME_ENV_VARS = (
    "AGENTIC_CAB_DATA_DIR",
    "AGENTIC_CAB_LOG_DIR",
    "AGENTIC_CAB_CHAT_DIR",
    "AGENTIC_CAB_GEOCODE_CACHE_DIR",
    "AGENTIC_CAB_WEB_PORT",
    "AGENTIC_CAB_MODEL_RUNTIME",
)

# Every module that builds a default model runtime when none is injected.
_DEFAULT_RUNTIME_SITES = (
    "agentic_cab.composition.build_model_runtime",
    "agentic_cab.web.app.build_model_runtime",
    "agentic_cab.scenarios.runner.build_model_runtime",
)


class _OfflineRuntime:
    """The default model runtime under test: fails the turn instead of calling a model."""

    async def run_turn(self, **_kwargs: object) -> tuple[str, list[dict[str, object]]]:
        raise RuntimeError("tests are offline: inject a model runtime")


@pytest.fixture(autouse=True)
def _offline_model_runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches a real model unless it is a `scenario` test.

    The default `sdk` runtime would spawn the user's Claude Code; a test that
    drives a turn without injecting a runtime gets a turn that fails instead.
    Tests that need a model inject one (`model_runtime=`, `model_runtime_factory=`,
    or a patch of one of these sites, which wins over this fixture).
    """
    if request.node.get_closest_marker("scenario") is not None:
        return
    for site in _DEFAULT_RUNTIME_SITES:
        monkeypatch.setattr(site, lambda *_a, **_k: _OfflineRuntime())


@pytest.fixture(autouse=True)
def _hermetic_runtime_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never inherit the caller's AGENTIC_CAB_* runtime settings.

    A developer (or a second instance) running the suite with these exported
    would otherwise change which dirs and port the composition roots resolve.
    Tests that exercise the variables set them explicitly with monkeypatch.
    """
    for name in _RUNTIME_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def meter() -> CostMeter:
    """A fresh InMemoryCostMeter per test — the P8 cost-ledger seam."""
    return InMemoryCostMeter()
