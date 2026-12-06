from datetime import UTC, datetime

import pytest
from pydantic import TypeAdapter, ValidationError

from agentic_cab.core.types import (
    TERMINAL_STATUSES,
    AddressRef,
    AppointmentIntent,
    AppointmentOptionDetails,
    Booking,
    BookingStatus,
    ConfirmationChannelKind,
    ConfirmationDetails,
    Intent,
    Money,
    Option,
    RideIntent,
    RideOptionDetails,
    RideRoute,
    RouteStop,
)


def _option() -> Option:
    return Option(
        option_id="opt-1",
        provider="uber-sim",
        title="UberX",
        price=Money(amount_cents=1500, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(vehicle_class="uberx", capacity=4),
        expires_at=datetime(2026, 5, 19, 13, 0, tzinfo=UTC),
    )


def test_booking_status_is_the_single_seven_value_vocabulary():
    assert {s.value for s in BookingStatus} == {  # noqa: S101 pytest assertion
        "requested",
        "matched",
        "driver_arriving",
        "in_progress",
        "completed",
        "cancelled",
        "failed",
    }


def test_terminal_statuses_are_completed_cancelled_failed():
    expected = {BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.FAILED}
    assert isinstance(TERMINAL_STATUSES, frozenset)  # noqa: S101 pytest assertion
    assert set(TERMINAL_STATUSES) == expected  # noqa: S101 pytest assertion


def test_booking_status_is_typed_enum():
    # A plain stored string validates into the enum member.
    b = Booking(booking_id="B1", draft_id="D1", status="matched", provider="p", summary=_option())  # type: ignore[arg-type]
    assert b.status is BookingStatus.MATCHED  # noqa: S101 pytest assertion
    assert b.status == "matched"  # noqa: S101 pytest assertion


@pytest.mark.parametrize("retired", ["en_route", "confirmed", "driver_assigned", "arrived"])
def test_booking_rejects_retired_status_words(retired: str):
    with pytest.raises(ValidationError):
        Booking(booking_id="B1", draft_id="D1", status=retired, provider="p", summary=_option())  # type: ignore[arg-type]


def test_money_is_integer_cents_only():
    m = Money(amount_cents=1234, currency="USD")
    assert m.amount_cents == 1234  # noqa: S101 pytest assertion
    with pytest.raises(ValidationError):
        Money(amount_cents=12.34, currency="USD")  # type: ignore[arg-type]


def test_ride_intent_defaults():
    intent = RideIntent(
        pickup=AddressRef(raw="A", formatted="A", lat=0.0, lng=0.0, confidence=1.0),
        dropoff=AddressRef(raw="B", formatted="B", lat=0.0, lng=0.0, confidence=1.0),
        when="now",
    )
    assert intent.kind == "ride"  # noqa: S101 pytest assertion
    assert intent.party_size == 1  # noqa: S101 pytest assertion


def test_option_details_discriminated():
    details = RideOptionDetails(vehicle_class="uberx", capacity=4)
    assert details.kind == "ride"  # noqa: S101 pytest assertion


def test_ride_route_has_no_raw_field():
    """RouteStop is the log-safe {formatted, lat, lng} shape — invariant 8."""
    assert set(RouteStop.model_fields) == {"formatted", "lat", "lng"}  # noqa: S101 pytest assertion
    with pytest.raises(ValidationError):
        RouteStop(formatted="A", lat=0.0, lng=0.0, raw="secret")  # type: ignore[call-arg]


def test_ride_route_is_frozen_and_optional_on_details():
    stop = RouteStop(formatted="A", lat=1.0, lng=2.0)
    route = RideRoute(pickup=stop, dropoff=stop, when="now", party_size=2)
    with pytest.raises(ValidationError):
        route.party_size = 3  # type: ignore[misc]
    assert RideOptionDetails(vehicle_class="uberx", capacity=4).route is None  # noqa: S101 pytest assertion
    details = RideOptionDetails(vehicle_class="uberx", capacity=4, route=route)
    assert details.route == route  # noqa: S101 pytest assertion


def _location() -> AddressRef:
    return AddressRef(raw="Clinic A", formatted="Clinic A", lat=37.77, lng=-122.41, confidence=1.0)


def test_appointment_intent_validates_required_fields():
    intent = AppointmentIntent(
        subject="GP check-up",
        earliest_at=datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
        latest_at=datetime(2026, 6, 1, 17, 0, tzinfo=UTC),
        location=_location(),
    )
    assert intent.kind == "appointment"  # noqa: S101 pytest assertion
    assert intent.subject == "GP check-up"  # noqa: S101 pytest assertion


def test_appointment_intent_missing_subject_raises():
    with pytest.raises(ValidationError):
        AppointmentIntent(  # type: ignore[call-arg]
            earliest_at=datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
            latest_at=datetime(2026, 6, 1, 17, 0, tzinfo=UTC),
            location=_location(),
        )


_intent_adapter: TypeAdapter[Intent] = TypeAdapter(Intent)


def test_intent_union_discriminator_routes_ride():
    raw = {
        "kind": "ride",
        "pickup": {"raw": "A", "formatted": "A", "lat": 0.0, "lng": 0.0, "confidence": 1.0},
        "dropoff": {"raw": "B", "formatted": "B", "lat": 0.0, "lng": 0.0, "confidence": 1.0},
        "when": "now",
    }
    intent = _intent_adapter.validate_python(raw)
    assert isinstance(intent, RideIntent)  # noqa: S101 pytest assertion
    assert intent.kind == "ride"  # noqa: S101 pytest assertion


def test_intent_union_discriminator_routes_appointment():
    raw = {
        "kind": "appointment",
        "subject": "GP check-up",
        "earliest_at": "2026-06-01T09:00:00+00:00",
        "latest_at": "2026-06-01T17:00:00+00:00",
        "location": {"raw": "C", "formatted": "C", "lat": 37.77, "lng": -122.41, "confidence": 1.0},
    }
    intent = _intent_adapter.validate_python(raw)
    assert isinstance(intent, AppointmentIntent)  # noqa: S101 pytest assertion
    assert intent.kind == "appointment"  # noqa: S101 pytest assertion


def test_appointment_option_details_discriminated():
    details = AppointmentOptionDetails(
        clinic="SF General",
        slot_at=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
        specialty="general",
    )
    assert details.kind == "appointment"  # noqa: S101 pytest assertion


def _evidence(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "presented_payload_hash": "a" * 64,
        "option_fingerprint": "b" * 64,
        "displayed_price": Money(amount_cents=1500, currency="USD"),
        "presented_at": datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
        "decided_at": datetime(2026, 5, 19, 12, 1, tzinfo=UTC),
        "channel": "scripted",
        "approver_id": "scripted",
    }
    fields.update(overrides)
    return fields


def test_confirmation_details_is_frozen():
    details = ConfirmationDetails.model_validate(_evidence())
    with pytest.raises(ValidationError):
        details.approver_id = "someone-else"  # type: ignore[misc]


def test_confirmation_details_rejects_extra_keys():
    with pytest.raises(ValidationError):
        ConfirmationDetails.model_validate(_evidence(summary="1 Market St"))


def test_confirmation_details_rejects_naive_datetimes():
    with pytest.raises(ValidationError):
        ConfirmationDetails.model_validate(_evidence(presented_at=datetime(2026, 5, 19, 12, 0)))
    with pytest.raises(ValidationError):
        ConfirmationDetails.model_validate(_evidence(decided_at=datetime(2026, 5, 19, 12, 1)))


def test_confirmation_details_rejects_unknown_channel():
    with pytest.raises(ValidationError):
        ConfirmationDetails.model_validate(_evidence(channel="sms"))


def test_confirmation_channel_kind_is_reexported_from_ports():
    from agentic_cab.core import ports

    assert ports.ConfirmationChannelKind is ConfirmationChannelKind  # noqa: S101 pytest assertion
