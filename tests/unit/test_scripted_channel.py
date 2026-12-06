from datetime import UTC, datetime

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.core.fingerprint import presented_payload_hash
from agentic_cab.core.ports import ConfirmationRequest
from agentic_cab.core.types import ConfirmationDetails, Money

_PRICE = Money(amount_cents=1500, currency="USD")


@pytest.mark.asyncio
async def test_match_approve() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    ch = ScriptedConfirmationChannel(
        script=[{"match": "UberX", "action": "approve"}],
        clock=clock,
    )
    res = await ch.request(
        ConfirmationRequest(
            subject_id="D",
            subject_kind="draft",
            summary="Confirm UberX for $15",
            fingerprint="f",
            displayed_price=_PRICE,
            expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
        )
    )
    assert res.approved is True  # noqa: S101 pytest assertion
    assert res.reason == "approved"  # noqa: S101 pytest assertion
    assert res.approver == "scripted"  # noqa: S101 pytest assertion
    assert res.approver_id == "scripted"  # noqa: S101 pytest assertion
    assert res.channel == "scripted"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_approve_carries_full_evidence_from_the_frozen_clock() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "approve"}], clock=clock)
    req = _req("Confirm UberX for $15")
    res = await ch.request(req)
    assert res.evidence == ConfirmationDetails(  # noqa: S101 pytest assertion
        presented_payload_hash=presented_payload_hash(req),
        option_fingerprint=req.fingerprint,
        displayed_price=_PRICE,
        presented_at=clock.now(),
        decided_at=clock.now(),
        channel="scripted",
        approver_id="scripted",
    )


@pytest.mark.asyncio
async def test_decline_carries_evidence_without_an_approver() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    ch = ScriptedConfirmationChannel(script=[{"match": "UberX", "action": "decline"}], clock=clock)
    req = _req("Confirm UberX for $15")
    res = await ch.request(req)
    assert res.evidence is not None  # noqa: S101 pytest assertion
    assert res.evidence.approver_id is None  # noqa: S101 pytest assertion
    assert res.evidence.channel == "scripted"  # noqa: S101 pytest assertion
    assert res.evidence.presented_payload_hash == presented_payload_hash(req)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_match_decline() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    ch = ScriptedConfirmationChannel(
        script=[{"match": "UberX", "action": "decline"}],
        clock=clock,
    )
    res = await ch.request(
        ConfirmationRequest(
            subject_id="D",
            subject_kind="draft",
            summary="Confirm UberX for $15",
            fingerprint="f",
            displayed_price=_PRICE,
            expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
        )
    )
    assert res.approved is False  # noqa: S101 pytest assertion
    assert res.reason == "declined"  # noqa: S101 pytest assertion
    assert res.approver_id is None  # noqa: S101 pytest assertion
    assert res.channel == "scripted"  # noqa: S101 pytest assertion


def _req(summary: str) -> ConfirmationRequest:
    return ConfirmationRequest(
        subject_id="D",
        subject_kind="draft",
        summary=summary,
        fingerprint="f",
        displayed_price=_PRICE,
        expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
    )


_ROUTE_SUMMARY = (
    "Confirm UberX?\nPickup: A (1.00000, 2.00000)\nDropoff: B (3.00000, 4.00000)\n"
    "Pickup time: now\nParty size: 1\nPrice: $15.00 USD"
)


@pytest.mark.asyncio
async def test_list_match_approves_only_when_every_substring_present() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    rule = {"match": ["UberX", "Pickup:", "Dropoff:"], "action": "approve"}
    ch = ScriptedConfirmationChannel(script=[rule], clock=clock)
    res = await ch.request(_req(_ROUTE_SUMMARY))
    assert res.approved is True  # noqa: S101 pytest assertion
    with pytest.raises(AssertionError):
        await ch.request(_req("Confirm UberX for $15"))  # no route labels → no match


@pytest.mark.asyncio
async def test_list_match_falls_through_to_next_rule() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    ch = ScriptedConfirmationChannel(
        script=[
            {"match": ["UberX", "Pickup:"], "action": "approve"},
            {"match": "Cancel UberX", "action": "decline"},
        ],
        clock=clock,
    )
    res = await ch.request(_req("Cancel UberX? Fee: $0.00 USD"))
    assert res.approved is False  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_no_match_raises() -> None:
    ch = ScriptedConfirmationChannel(
        script=[{"match": "something-else", "action": "approve"}],
        clock=FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC)),
    )
    with pytest.raises(AssertionError):
        await ch.request(
            ConfirmationRequest(
                subject_id="D",
                subject_kind="draft",
                summary="UberX",
                fingerprint="f",
                displayed_price=_PRICE,
                expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
            )
        )
