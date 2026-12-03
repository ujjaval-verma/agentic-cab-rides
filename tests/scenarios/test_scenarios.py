"""Parameterized validator for `scenarios/*.yaml`.

Catches a scenario added with a typo'd invariant kind, a missing
required schema field, or a non-list `user_turns`.  Runs in
`make test-fast` (no LLM, no provider, no network).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agentic_cab.core.types import Money, Option, RideOptionDetails, RideRoute, RouteStop
from agentic_cab.scenarios.invariants import CHECKERS
from agentic_cab.scenarios.runner import turn_advance
from agentic_cab.tools.cancel import cancel_summary
from agentic_cab.tools.confirm import confirm_summary

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCENARIOS_DIR = _REPO_ROOT / "scenarios"

_REQUIRED_TOP_LEVEL_KEYS = (
    "name",
    "clock",
    "sim",
    "confirmation",
    "user_turns",
    "invariants",
)


def _scenario_paths() -> list[Path]:
    return sorted(_SCENARIOS_DIR.glob("*.yaml"))


def _scenario_ids(paths: list[Path]) -> list[str]:
    return [p.name for p in paths]


_PATHS = _scenario_paths()


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_has_required_top_level_keys(scenario_path: Path) -> None:
    scn = yaml.safe_load(scenario_path.read_text())
    assert isinstance(scn, dict), f"{scenario_path.name}: YAML root must be a mapping"  # noqa: S101 pytest assertion
    missing = [k for k in _REQUIRED_TOP_LEVEL_KEYS if k not in scn]
    assert not missing, f"{scenario_path.name} missing required keys: {missing}"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_user_turns_is_nonempty_string_list(scenario_path: Path) -> None:
    scn = yaml.safe_load(scenario_path.read_text())
    user_turns = scn.get("user_turns")
    assert isinstance(user_turns, list), f"{scenario_path.name}: user_turns must be a list"  # noqa: S101 pytest assertion
    assert user_turns, f"{scenario_path.name}: user_turns must be non-empty"  # noqa: S101 pytest assertion
    assert all(isinstance(t, str) for t in user_turns), (  # noqa: S101 pytest assertion
        f"{scenario_path.name}: every user_turns entry must be a string"
    )


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_confirmation_has_channel(scenario_path: Path) -> None:
    scn = yaml.safe_load(scenario_path.read_text())
    conf = scn.get("confirmation")
    assert isinstance(conf, dict), f"{scenario_path.name}: confirmation must be a mapping"  # noqa: S101 pytest assertion
    assert "channel" in conf, f"{scenario_path.name}: confirmation.channel is required"  # noqa: S101 pytest assertion


def _unknown_invariant_kinds(scn: dict) -> list[str]:
    """Return the list of invariant.kind values in ``scn`` not present in CHECKERS."""
    invariants = scn.get("invariants") or []
    return [inv["kind"] for inv in invariants if inv["kind"] not in CHECKERS]


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_invariant_kinds_are_known(scenario_path: Path) -> None:
    scn = yaml.safe_load(scenario_path.read_text())
    unknown = _unknown_invariant_kinds(scn)
    assert not unknown, (  # noqa: S101 pytest assertion
        f"{scenario_path.name} references unknown invariant kinds: {unknown}. "
        f"Known kinds: {sorted(CHECKERS)}"
    )


_ROUTE_LABELS = ("Pickup:", "Dropoff:", "Pickup time:", "Party size:")


def _uberx_option_with_route() -> Option:
    return Option(
        option_id="opt-uberx-synthetic",
        provider="uber-sim",
        title="UberX — ~5 min",
        price=Money(amount_cents=1500, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(
            vehicle_class="uberx",
            capacity=4,
            route=RideRoute(
                pickup=RouteStop(formatted="Pickup Place", lat=37.79, lng=-122.39),
                dropoff=RouteStop(formatted="Dropoff Place", lat=37.62, lng=-122.38),
                when="now",
                party_size=1,
            ),
        ),
        expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
    )


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_confirm_rule_requires_route_labels(scenario_path: Path) -> None:
    """The approve rule for a booking must see the route, not just title and price."""
    scn = yaml.safe_load(scenario_path.read_text())
    script = scn["confirmation"].get("script") or []
    route_rules = [
        r
        for r in script
        if r.get("action") == "approve"
        and isinstance(r.get("match"), list)
        and all(label in r["match"] for label in _ROUTE_LABELS)
    ]
    assert route_rules, f"{scenario_path.name}: no approve rule matching route labels"  # noqa: S101 pytest assertion
    summary = confirm_summary(_uberx_option_with_route())
    assert any(all(s in summary for s in r["match"]) for r in route_rules), (  # noqa: S101 pytest assertion
        f"{scenario_path.name}: route rule does not match confirm_summary output"
    )


_CANCEL_LABELS = ("Cancel UberX", *_ROUTE_LABELS, "Fee:")


def _rule_matches(pattern: str | list[str], summary: str) -> bool:
    """Same semantics as ScriptedConfirmationChannel: substring, or every substring."""
    if isinstance(pattern, str):
        return pattern in summary
    return all(part in summary for part in pattern)


def _is_cancel_rule(rule: dict) -> bool:
    match = rule.get("match")
    parts = [match] if isinstance(match, str) else (match or [])
    return rule.get("action") in ("approve", "decline") and any("Cancel" in p for p in parts)


_CANCEL_PATHS = [
    p
    for p in _PATHS
    if any(
        _is_cancel_rule(r)
        for r in (yaml.safe_load(p.read_text())["confirmation"].get("script") or [])
    )
]


def test_some_scenario_has_a_cancel_rule() -> None:
    """Sanity check — without this the cancel-rule test runs zero cases silently."""
    assert _CANCEL_PATHS  # noqa: S101 pytest assertion


@pytest.mark.parametrize("scenario_path", _CANCEL_PATHS, ids=_scenario_ids(_CANCEL_PATHS))
def test_scenario_cancel_rules_match_cancel_summary(scenario_path: Path) -> None:
    """Cancel rules see the route and fee, and are the first rule to match a cancel prompt."""
    scn = yaml.safe_load(scenario_path.read_text())
    script = scn["confirmation"].get("script") or []
    summary = cancel_summary(_uberx_option_with_route(), Money(amount_cents=0, currency="USD"))
    for rule in filter(_is_cancel_rule, script):
        assert isinstance(rule["match"], list), f"{scenario_path.name}: cancel rule must be a list"  # noqa: S101 pytest assertion
        missing = [label for label in _CANCEL_LABELS if label not in rule["match"]]
        assert not missing, f"{scenario_path.name}: cancel rule missing labels {missing}"  # noqa: S101 pytest assertion
        assert _rule_matches(rule["match"], summary), (  # noqa: S101 pytest assertion
            f"{scenario_path.name}: cancel rule does not match cancel_summary output"
        )
    # Rules are first-match-wins: no non-cancel rule may approve the cancel prompt first.
    first = next(r for r in script if _rule_matches(r["match"], summary))
    assert _is_cancel_rule(first), (  # noqa: S101 pytest assertion
        f"{scenario_path.name}: a non-cancel rule matches the cancel prompt first: {first!r}"
    )


@pytest.mark.parametrize("scenario_path", _PATHS, ids=_scenario_ids(_PATHS))
def test_scenario_clock_advances_are_valid(scenario_path: Path) -> None:
    """`clock.advance_before_turn`, when present, maps a user_turns index to seconds >= 0."""
    scn = yaml.safe_load(scenario_path.read_text())
    advances = scn["clock"].get("advance_before_turn")
    if advances is None:
        return
    assert isinstance(advances, dict), f"{scenario_path.name}: must be a mapping"  # noqa: S101 pytest assertion
    n_turns = len(scn["user_turns"])
    for idx, seconds in advances.items():
        bad_idx = f"{scenario_path.name}: {idx!r} is not a valid user_turns index"
        assert type(idx) is int, bad_idx  # noqa: S101 pytest assertion
        assert 0 <= idx < n_turns, bad_idx  # noqa: S101 pytest assertion
        bad_secs = f"{scenario_path.name}: turn {idx} advance must be non-negative int seconds"
        assert type(seconds) is int, bad_secs  # noqa: S101 pytest assertion
        assert seconds >= 0, bad_secs  # noqa: S101 pytest assertion


def test_turn_advance_reads_clock_advance_before_turn() -> None:
    scn = {"clock": {"start": "2026-05-19T12:00:00+00:00", "advance_before_turn": {2: 90}}}
    assert turn_advance(scn, 2) == timedelta(seconds=90)  # noqa: S101 pytest assertion
    assert turn_advance(scn, 0) == timedelta(0)  # noqa: S101 pytest assertion
    assert turn_advance({"clock": {"start": "x"}}, 1) == timedelta(0)  # noqa: S101 pytest assertion


def test_scenarios_dir_is_nonempty() -> None:
    """Sanity check — without this the parametrized tests run zero cases silently."""
    assert _PATHS, "no scenarios found under scenarios/"  # noqa: S101 pytest assertion


def test_validator_catches_unknown_invariant_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scenario referencing a non-existent invariant kind must fail the validator."""
    bad_dir = tmp_path / "scenarios"
    bad_dir.mkdir()
    bad = {
        "name": "bad",
        "clock": {"start": "2026-05-19T12:00:00+00:00", "mode": "frozen"},
        "sim": {"rng_seed": 0},
        "confirmation": {"channel": "scripted", "script": []},
        "user_turns": ["hi"],
        "invariants": [{"kind": "no_such_checker"}],
    }
    bad_path = bad_dir / "99_bad.yaml"
    bad_path.write_text(yaml.safe_dump(bad))

    scn = yaml.safe_load(bad_path.read_text())
    unknown = _unknown_invariant_kinds(scn)
    assert unknown == ["no_such_checker"]  # noqa: S101 pytest assertion
