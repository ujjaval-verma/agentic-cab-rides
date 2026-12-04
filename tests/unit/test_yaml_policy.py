"""YAML policy engine: each rule, how violations combine, the hash, and load errors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from agentic_cab.adapters.policy.yaml_policy import DEFAULT_POLICY_PATH, YamlPolicy, load_policy
from agentic_cab.core.ports import (
    CancelPolicyRequest,
    GeoPoint,
    PolicyDecision,
    PolicyReason,
    RidePolicyRequest,
)
from agentic_cab.core.types import Money

_ALLOW = PolicyDecision(decision="allow")
_BOX = {"min_lat": 37.0, "max_lat": 38.0, "min_lng": -123.0, "max_lng": -122.0}


def _policy(*, version: int = 1, **rules: Any) -> YamlPolicy:
    return YamlPolicy({"policy_id": "test", "version": version, "currency": "USD", "rules": rules})


def _ride(**overrides: Any) -> RidePolicyRequest:
    fields: dict[str, Any] = {
        "price": Money(amount_cents=1000, currency="USD"),
        "spent_today_cents": 0,
        "pickup_at": datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
        "surge_multiplier": Decimal("1"),
        "pickup": GeoPoint(lat=37.5, lng=-122.5),
        "dropoff": GeoPoint(lat=37.6, lng=-122.4),
    }
    return RidePolicyRequest(**(fields | overrides))


def _deny(*reasons: PolicyReason) -> PolicyDecision:
    return PolicyDecision(decision="deny", reasons=reasons)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 5, 19, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("rules", "request_fields", "violation"),
    [
        ({"ride_spend_cap": {"max_cents": 1001}}, {}, None),
        ({"ride_spend_cap": {"max_cents": 1000}}, {}, None),
        ({"ride_spend_cap": {"max_cents": 999}}, {}, PolicyReason.OVER_RIDE_CAP),
        ({"daily_spend_cap": {"max_cents": 3000}}, {"spent_today_cents": 500}, None),
        ({"daily_spend_cap": {"max_cents": 3000}}, {"spent_today_cents": 2000}, None),
        (
            {"daily_spend_cap": {"max_cents": 3000}},
            {"spent_today_cents": 2001},
            PolicyReason.OVER_DAILY_CAP,
        ),
        ({"surge_cap": {"max_multiplier": 2.0}}, {}, None),
        ({"surge_cap": {"max_multiplier": 2.0}}, {"surge_multiplier": Decimal("2")}, None),
        (
            {"surge_cap": {"max_multiplier": 2.0}},
            {"surge_multiplier": Decimal("2.1")},
            PolicyReason.OVER_SURGE_CAP,
        ),
        (
            {"surge_cap": {"max_multiplier": 2.0}},
            {"surge_multiplier": None},
            PolicyReason.OVER_SURGE_CAP,
        ),
        ({"geofence": _BOX}, {}, None),
        ({"geofence": _BOX}, {"pickup": GeoPoint(lat=37.0, lng=-123.0)}, None),
        (
            {"geofence": _BOX},
            {"pickup": GeoPoint(lat=36.9, lng=-122.5)},
            PolicyReason.OUTSIDE_GEOFENCE,
        ),
        (
            {"geofence": _BOX},
            {"dropoff": GeoPoint(lat=37.5, lng=-121.9)},
            PolicyReason.OUTSIDE_GEOFENCE,
        ),
    ],
)
def test_rule(
    rules: dict[str, Any], request_fields: dict[str, Any], violation: PolicyReason | None
) -> None:
    expected = _ALLOW if violation is None else _deny(violation)
    assert _policy(**rules).evaluate(_ride(**request_fields)) == expected  # noqa: S101 pytest assertion


@pytest.mark.parametrize(
    ("start", "end", "pickup_at", "allowed"),
    [
        ("06:00", "22:00", _at(12), True),
        ("06:00", "22:00", _at(6), True),
        ("06:00", "22:00", _at(21, 59), True),
        ("06:00", "22:00", _at(22), False),
        ("06:00", "22:00", _at(5, 59), False),
        # Wraps midnight.
        ("22:00", "06:00", _at(23), True),
        ("22:00", "06:00", _at(5, 59), True),
        ("22:00", "06:00", _at(6), False),
        ("22:00", "06:00", _at(12), False),
        # 23:30 at UTC+2 is 21:30 UTC.
        (
            "06:00",
            "22:00",
            datetime(2026, 5, 19, 23, 30, tzinfo=timezone(timedelta(hours=2))),
            True,
        ),
    ],
)
def test_time_window(start: str, end: str, pickup_at: datetime, *, allowed: bool) -> None:
    policy = _policy(time_window={"start": start, "end": end})
    expected = _ALLOW if allowed else _deny(PolicyReason.OUTSIDE_TIME_WINDOW)
    assert policy.evaluate(_ride(pickup_at=pickup_at)) == expected  # noqa: S101 pytest assertion


def test_escalate_rule_escalates() -> None:
    policy = _policy(ride_spend_cap={"max_cents": 1, "on_violation": "escalate"})
    assert policy.evaluate(_ride()) == PolicyDecision(  # noqa: S101 pytest assertion
        decision="escalate", reasons=(PolicyReason.OVER_RIDE_CAP,)
    )


def test_deny_outranks_escalate_and_reports_every_deny_reason() -> None:
    policy = _policy(
        ride_spend_cap={"max_cents": 1, "on_violation": "escalate"},
        daily_spend_cap={"max_cents": 1},
        surge_cap={"max_multiplier": "0.5"},
    )
    assert policy.evaluate(_ride()) == _deny(  # noqa: S101 pytest assertion
        PolicyReason.OVER_SURGE_CAP, PolicyReason.OVER_DAILY_CAP
    )


def test_ride_in_another_currency_is_denied() -> None:
    policy = _policy(ride_spend_cap={"max_cents": 1})
    price = Money(amount_cents=2, currency="EUR")
    assert policy.evaluate(_ride(price=price)) == _deny(  # noqa: S101 pytest assertion
        PolicyReason.CURRENCY_MISMATCH
    )


def test_cancel_is_allowed_by_a_policy_that_denies_every_ride() -> None:
    policy = _policy(ride_spend_cap={"max_cents": 0})
    assert policy.evaluate(_ride()).decision == "deny"  # noqa: S101 pytest assertion
    assert policy.evaluate(CancelPolicyRequest(booking_id="B")) == _ALLOW  # noqa: S101 pytest assertion


def test_editing_a_cap_changes_the_hash_but_formatting_does_not(tmp_path: Path) -> None:
    text = DEFAULT_POLICY_PATH.read_text()
    reformatted = tmp_path / "p.yaml"
    reformatted.write_text(yaml.safe_dump(yaml.safe_load(text)) + "\n# a comment\n")
    edited = yaml.safe_load(text)
    edited["rules"]["ride_spend_cap"]["max_cents"] += 1

    default = load_policy(DEFAULT_POLICY_PATH).ref
    assert load_policy(reformatted).ref == default  # noqa: S101 pytest assertion
    changed = YamlPolicy(edited).ref
    assert (changed.policy_id, changed.version) == (default.policy_id, default.version)  # noqa: S101 pytest assertion
    assert changed.content_hash != default.content_hash  # noqa: S101 pytest assertion


@pytest.mark.parametrize(
    "rules",
    [
        "ride_spend_capp: {max_cents: 1}",
        "ride_spend_cap: {max_cents: 1, on_violatoin: escalate}",
        "ride_spend_cap: {max_cents: 5.0}",
        "time_window: {start: 22:00, end: '06:00'}",
        "time_window: {start: '06:00', end: '06:00'}",
        "geofence: {min_lat: 38, max_lat: 37, min_lng: -123, max_lng: -122}",
    ],
)
def test_malformed_rules_fail_at_load(tmp_path: Path, rules: str) -> None:
    path = tmp_path / "p.yaml"
    path.write_text(f"policy_id: p\nversion: 1\ncurrency: USD\nrules:\n  {rules}\n")
    with pytest.raises(ValidationError):
        load_policy(path)


def test_naive_pickup_time_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _ride(pickup_at=datetime(2026, 5, 19, 12, 0))


@pytest.mark.parametrize(
    ("decision", "reasons"), [("deny", ()), ("allow", (PolicyReason.OVER_RIDE_CAP,))]
)
def test_only_allow_has_no_reason(decision: Any, reasons: tuple[PolicyReason, ...]) -> None:
    with pytest.raises(ValidationError):
        PolicyDecision(decision=decision, reasons=reasons)
