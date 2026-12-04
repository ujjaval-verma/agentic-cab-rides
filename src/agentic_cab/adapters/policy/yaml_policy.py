"""PolicyPort over a YAML document of optional ride rules. Cancels are always allowed."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from agentic_cab.core.fingerprint import fingerprint
from agentic_cab.core.ports import (
    CancelPolicyRequest,
    GeoPoint,
    PolicyDecision,
    PolicyReason,
    PolicyRef,
    PolicyRequest,
    RidePolicyRequest,
)

DEFAULT_POLICY_PATH = Path(__file__).with_name("default.yaml")

_Cents = Annotated[StrictInt, Field(ge=0)]
# A string, not `time`: YAML reads an unquoted 22:00 as the integer 1320, which `time`
# would accept as 00:22. Zero-padded, so string order is time order.
_HourMinute = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Rule(_Model):
    on_violation: Literal["deny", "escalate"] = "deny"


class _SpendCap(_Rule):
    max_cents: _Cents


class _SurgeCap(_Rule):
    max_multiplier: Annotated[Decimal, Field(gt=0)]


class _TimeWindow(_Rule):
    """UTC, from ``start`` up to but not including ``end``. May wrap midnight."""

    start: _HourMinute
    end: _HourMinute

    @model_validator(mode="after")
    def _not_empty(self: Self) -> Self:
        if self.start == self.end:
            raise ValueError("start and end must differ; omit the rule to allow any time")
        return self

    def contains(self: Self, at: datetime) -> bool:
        hhmm = at.astimezone(UTC).strftime("%H:%M")
        if self.start < self.end:
            return self.start <= hhmm < self.end
        return hhmm >= self.start or hhmm < self.end


class _Geofence(_Rule):
    """A latitude/longitude box, edges included."""

    min_lat: Annotated[float, Field(ge=-90, le=90)]
    max_lat: Annotated[float, Field(ge=-90, le=90)]
    min_lng: Annotated[float, Field(ge=-180, le=180)]
    max_lng: Annotated[float, Field(ge=-180, le=180)]

    @model_validator(mode="after")
    def _not_empty(self: Self) -> Self:
        if self.min_lat > self.max_lat or self.min_lng > self.max_lng:
            raise ValueError("each min must not exceed its max")
        return self

    def contains(self: Self, point: GeoPoint) -> bool:
        return (
            self.min_lat <= point.lat <= self.max_lat and self.min_lng <= point.lng <= self.max_lng
        )


class _Rules(_Model):
    ride_spend_cap: _SpendCap | None = None
    daily_spend_cap: _SpendCap | None = None
    surge_cap: _SurgeCap | None = None
    time_window: _TimeWindow | None = None
    geofence: _Geofence | None = None


class _PolicyDocument(_Model):
    policy_id: str
    version: StrictInt
    currency: str
    rules: _Rules


class YamlPolicy:
    """Evaluates one parsed policy document. An invalid document raises here, at load."""

    def __init__(self: Self, document: object) -> None:
        self._document = _PolicyDocument.model_validate(document)
        self._ref = PolicyRef(
            policy_id=self._document.policy_id,
            version=self._document.version,
            content_hash=fingerprint(self._document),
        )

    @property
    def ref(self: Self) -> PolicyRef:
        return self._ref

    def evaluate(self: Self, request: PolicyRequest) -> PolicyDecision:
        if isinstance(request, CancelPolicyRequest):
            return PolicyDecision(decision="allow")
        violations = list(self._violations(request))
        denied = tuple(reason for effect, reason in violations if effect == "deny")
        if denied:
            return PolicyDecision(decision="deny", reasons=denied)
        if violations:
            return PolicyDecision(
                decision="escalate", reasons=tuple(reason for _, reason in violations)
            )
        return PolicyDecision(decision="allow")

    def _violations(
        self: Self, ride: RidePolicyRequest
    ) -> Iterator[tuple[Literal["deny", "escalate"], PolicyReason]]:
        rules = self._document.rules
        if (surge := rules.surge_cap) and (
            ride.surge_multiplier is None or ride.surge_multiplier > surge.max_multiplier
        ):
            yield surge.on_violation, PolicyReason.OVER_SURGE_CAP
        if (window := rules.time_window) and not window.contains(ride.pickup_at):
            yield window.on_violation, PolicyReason.OUTSIDE_TIME_WINDOW
        if (fence := rules.geofence) and not (
            fence.contains(ride.pickup) and fence.contains(ride.dropoff)
        ):
            yield fence.on_violation, PolicyReason.OUTSIDE_GEOFENCE
        if ride.price.currency != self._document.currency:
            yield "deny", PolicyReason.CURRENCY_MISMATCH
            return  # the spend caps below cannot be compared with this price
        cents = ride.price.amount_cents
        if (cap := rules.ride_spend_cap) and cents > cap.max_cents:
            yield cap.on_violation, PolicyReason.OVER_RIDE_CAP
        if (cap := rules.daily_spend_cap) and ride.spent_today_cents + cents > cap.max_cents:
            yield cap.on_violation, PolicyReason.OVER_DAILY_CAP


def load_policy(path: Path) -> YamlPolicy:
    return YamlPolicy(yaml.safe_load(path.read_text(encoding="utf-8")))


__all__ = ["DEFAULT_POLICY_PATH", "YamlPolicy", "load_policy"]
