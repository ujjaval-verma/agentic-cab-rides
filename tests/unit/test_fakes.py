"""Self-tests for tests/_fakes.py: the approving fakes carry honest evidence."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.core.ports import ConfirmationRequest, confirmation_evidence
from agentic_cab.core.types import Money
from tests._fakes import CapturingChannel, approve


def _req() -> ConfirmationRequest:
    return ConfirmationRequest(
        subject_id="D",
        subject_kind="draft",
        summary="Confirm UberX?",
        fingerprint="f" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=datetime(2026, 5, 19, 12, 5, tzinfo=UTC),
    )


def test_approve_builds_evidence_through_the_port_helper() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    req = _req()
    result = approve(req, clock)
    assert result.approved is True  # noqa: S101 pytest assertion
    assert result.approver_id == "spy"  # noqa: S101 pytest assertion
    assert result.evidence == confirmation_evidence(  # noqa: S101 pytest assertion
        req,
        presented_at=clock.now(),
        decided_at=clock.now(),
        channel="scripted",
        approver_id="spy",
    )


def test_approve_names_the_given_approver() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    result = approve(_req(), clock, approver="scripted")
    assert result.approver == "scripted"  # noqa: S101 pytest assertion
    assert result.evidence is not None  # noqa: S101 pytest assertion
    assert result.evidence.approver_id == "scripted"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_capturing_channel_approves_with_evidence() -> None:
    clock = FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC))
    channel = CapturingChannel(clock)
    req = _req()
    result = await channel.request(req)
    assert channel.captured == [req]  # noqa: S101 pytest assertion
    assert result == approve(req, clock)  # noqa: S101 pytest assertion
