from datetime import UTC, datetime

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.core.fingerprint import fingerprint
from agentic_cab.core.ids import new_draft_id
from agentic_cab.core.types import (
    AddressRef,
    Booking,
    CancelQuote,
    Draft,
    Money,
    NotCancellable,
    Option,
    RideIntent,
    RideOptionDetails,
    RideRoute,
    RouteStop,
)


@pytest.fixture
def sim() -> UberSimAdapter:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    return UberSimAdapter(clock=clock, rng_seed=42)


@pytest.mark.asyncio
async def test_discover_returns_uberx_option(sim: UberSimAdapter) -> None:
    intent = RideIntent(
        pickup=AddressRef(raw="A", formatted="A", lat=37.7749, lng=-122.4194, confidence=1.0),
        dropoff=AddressRef(raw="B", formatted="B", lat=37.7849, lng=-122.4094, confidence=1.0),
        when="now",
    )
    options = await sim.discover(intent)
    # P3: sim now returns all 4 vehicle classes
    assert len(options) == 4  # noqa: S101 pytest assertion
    vehicle_classes = {
        o.details.vehicle_class for o in options if isinstance(o.details, RideOptionDetails)
    }
    assert "uberx" in vehicle_classes  # noqa: S101 pytest assertion
    assert all(o.price.amount_cents > 0 for o in options)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_discover_copies_route_into_every_option(sim: UberSimAdapter) -> None:
    when = datetime(2026, 5, 19, 13, 0, tzinfo=UTC)
    intent = RideIntent(
        pickup=AddressRef(
            raw="a raw", formatted="A St", lat=37.7749, lng=-122.4194, confidence=1.0
        ),
        dropoff=AddressRef(
            raw="b raw", formatted="B St", lat=37.7849, lng=-122.4094, confidence=1.0
        ),
        when=when,
        party_size=3,
    )
    expected = RideRoute(
        pickup=RouteStop(formatted="A St", lat=37.7749, lng=-122.4194),
        dropoff=RouteStop(formatted="B St", lat=37.7849, lng=-122.4094),
        when=when,
        party_size=3,
    )
    options = await sim.discover(intent)
    for o in options:
        assert isinstance(o.details, RideOptionDetails)  # noqa: S101 pytest assertion
        assert o.details.route == expected  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_prepare_fingerprint_covers_route(sim: UberSimAdapter) -> None:
    intent = RideIntent(
        pickup=AddressRef(raw="A", formatted="A", lat=37.7749, lng=-122.4194, confidence=1.0),
        dropoff=AddressRef(raw="B", formatted="B", lat=37.7849, lng=-122.4094, confidence=1.0),
        when="now",
    )
    opt = (await sim.discover(intent))[0]
    draft = await sim.prepare(opt.option_id)
    assert isinstance(draft.option_snapshot.details, RideOptionDetails)  # noqa: S101 pytest assertion
    assert draft.option_snapshot.details.route is not None  # noqa: S101 pytest assertion
    assert draft.fingerprint == fingerprint(opt)  # noqa: S101 pytest assertion
    no_route = opt.model_copy(update={"details": opt.details.model_copy(update={"route": None})})
    assert draft.fingerprint != fingerprint(no_route)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_confirm_uses_the_passed_draft(sim: UberSimAdapter) -> None:
    """The adapter has never seen this draft (e.g. it was prepared before a restart)."""
    draft = Draft(
        draft_id=new_draft_id(),
        option_snapshot=_OPT,
        fingerprint=fingerprint(_OPT),
        created_at=_NOW,
        expires_at=_NOW,
    )
    booking = await sim.confirm(draft, idempotency_key="K-unsaved")
    assert booking.draft_id == draft.draft_id  # noqa: S101 pytest assertion
    assert booking.summary == draft.option_snapshot  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_prepare_then_confirm_returns_booking(sim: UberSimAdapter) -> None:
    intent = RideIntent(
        pickup=AddressRef(raw="A", formatted="A", lat=37.7749, lng=-122.4194, confidence=1.0),
        dropoff=AddressRef(raw="B", formatted="B", lat=37.7849, lng=-122.4094, confidence=1.0),
        when="now",
    )
    options = await sim.discover(intent)
    opt = options[0]
    draft = await sim.prepare(opt.option_id)
    booking = await sim.confirm(draft, idempotency_key="K1")
    # P3: sim starts booking at "requested" (state machine initial state)
    assert booking.status == "requested"  # noqa: S101 pytest assertion
    assert booking.draft_id == draft.draft_id  # noqa: S101 pytest assertion


# ---------------------------------------------------------------------------
# quote_cancel_fee — all status branches
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 5, 19, 12, 0, tzinfo=UTC)
_OPT = Option(
    option_id="opt-test",
    provider="uber-sim",
    title="UberX — test",
    price=Money(amount_cents=500, currency="USD"),
    eta_seconds=120,
    when=None,
    details=RideOptionDetails(vehicle_class="uberx", capacity=4),
    expires_at=_NOW,
)


def _make_booking(status: str) -> Booking:
    """A booking the adapter has never seen, bypassing discover/prepare/confirm."""
    return Booking(
        booking_id="bk-test-" + status,
        draft_id=new_draft_id(),
        status=status,  # type: ignore[arg-type]
        provider="uber-sim",
        summary=_OPT,
    )


@pytest.mark.parametrize(
    ("status", "expected_fee_cents"),
    [
        ("requested", 0),
        ("matched", 0),
        ("driver_arriving", 500),
    ],
)
@pytest.mark.asyncio
async def test_quote_cancel_fee_by_status(
    sim: UberSimAdapter, status: str, expected_fee_cents: int
) -> None:
    quote = await sim.quote_cancel_fee(_make_booking(status))
    assert isinstance(quote, CancelQuote)  # noqa: S101 pytest assertion
    assert quote.fee == Money(amount_cents=expected_fee_cents, currency="USD")  # noqa: S101 pytest assertion
    assert quote.status_at_quote == status  # noqa: S101 pytest assertion


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("in_progress", "ride_in_progress"),
        ("completed", "completed"),
        ("cancelled", "already_terminal"),
        ("failed", "already_terminal"),
    ],
)
@pytest.mark.asyncio
async def test_quote_cancel_fee_not_cancellable_without_raising(
    sim: UberSimAdapter, status: str, reason: str
) -> None:
    quote = await sim.quote_cancel_fee(_make_booking(status))
    assert isinstance(quote, NotCancellable)  # noqa: S101 pytest assertion
    assert quote.reason == reason  # noqa: S101 pytest assertion
    assert quote.status_at_quote == status  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_track_without_a_start_time_keeps_the_known_status(sim: UberSimAdapter) -> None:
    booking = _make_booking("matched")
    assert await sim.track(booking) == booking  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_quote_and_cancel_use_the_passed_booking(sim: UberSimAdapter) -> None:
    booking = _make_booking("driver_arriving")
    quote = await sim.quote_cancel_fee(booking)
    cancelled = await sim.cancel(booking, idempotency_key="K")
    assert isinstance(quote, CancelQuote)  # noqa: S101 pytest assertion
    assert cancelled.booking_id == booking.booking_id  # noqa: S101 pytest assertion
    assert cancelled.status == "cancelled"  # noqa: S101 pytest assertion
    assert cancelled.cancellation is not None  # noqa: S101 pytest assertion
    assert cancelled.cancellation.fee == quote.fee  # noqa: S101 pytest assertion


@pytest.mark.parametrize("status", ["in_progress", "completed"])
@pytest.mark.asyncio
async def test_cancel_refuses_not_cancellable_ride(sim: UberSimAdapter, status: str) -> None:
    """Adapter-boundary guard; cancel_booking rejects before ever reaching it."""
    with pytest.raises(ValueError, match="cannot cancel"):
        await sim.cancel(_make_booking(status), idempotency_key="K")
