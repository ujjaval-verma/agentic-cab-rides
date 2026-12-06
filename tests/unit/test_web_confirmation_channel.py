"""Tests for WebConfirmationChannel (web/channel.py)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.core.fingerprint import presented_payload_hash
from agentic_cab.core.ids import new_principal_id
from agentic_cab.core.ports import ConfirmationChannel, ConfirmationRequest
from agentic_cab.core.types import ConfirmationDetails, Money
from agentic_cab.web.channel import WebConfirmationChannel
from agentic_cab.web.sse import SessionEventBus
from tests.unit._web_helpers import await_pending

_SESSION = "sess-web-confirm"


def _make_req(
    *, subject_id: str = "draft-001", seconds_until_expiry: float = 60.0
) -> ConfirmationRequest:
    return ConfirmationRequest(
        subject_id=subject_id,
        subject_kind="draft",
        summary="Book UberX $15.00 from A to B",
        fingerprint="a" * 64,
        displayed_price=Money(amount_cents=1500, currency="USD"),
        expires_at=datetime.now(UTC) + timedelta(seconds=seconds_until_expiry),
    )


_CLOCK_START = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)


def _channel(
    bus: SessionEventBus,
    principal_id: str | None = None,
    *,
    clock: FrozenClock | None = None,
) -> WebConfirmationChannel:
    return WebConfirmationChannel(
        bus=bus,
        session_id=_SESSION,
        principal_id=principal_id or new_principal_id(),
        clock=clock or FrozenClock(start=_CLOCK_START),
    )


def test_clock_is_required() -> None:
    with pytest.raises(TypeError):
        WebConfirmationChannel(  # type: ignore[call-arg]
            bus=SessionEventBus(), session_id=_SESSION, principal_id=new_principal_id()
        )


@pytest.mark.asyncio
async def test_evidence_times_come_from_the_injected_clock() -> None:
    clock = FrozenClock(start=_CLOCK_START)
    principal_id = new_principal_id()
    channel = _channel(SessionEventBus(), principal_id, clock=clock)
    req = _make_req(subject_id="draft-evidence")

    task = asyncio.ensure_future(channel.request(req))
    await await_pending(channel)
    clock.tick(timedelta(seconds=30))
    assert channel.resolve(req.subject_id, approved=True) is True  # noqa: S101 pytest assertion
    result = await asyncio.wait_for(task, timeout=2.0)

    decided = _CLOCK_START + timedelta(seconds=30)
    assert result.approved_at == decided  # noqa: S101 pytest assertion
    assert result.evidence == ConfirmationDetails(  # noqa: S101 pytest assertion
        presented_payload_hash=presented_payload_hash(req),
        option_fingerprint=req.fingerprint,
        displayed_price=req.displayed_price,
        presented_at=_CLOCK_START,
        decided_at=decided,
        channel="web",
        approver_id=principal_id,
    )


@pytest.mark.asyncio
async def test_decline_evidence_has_no_approver() -> None:
    clock = FrozenClock(start=_CLOCK_START)
    channel = _channel(SessionEventBus(), clock=clock)
    req = _make_req(subject_id="draft-evidence-decline")

    task = asyncio.ensure_future(channel.request(req))
    await await_pending(channel)
    channel.resolve(req.subject_id, approved=False)
    result = await asyncio.wait_for(task, timeout=2.0)

    assert result.evidence is not None  # noqa: S101 pytest assertion
    assert result.evidence.approver_id is None  # noqa: S101 pytest assertion
    assert result.evidence.channel == "web"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_timeout_evidence_has_no_approver() -> None:
    clock = FrozenClock(start=_CLOCK_START)
    channel = _channel(SessionEventBus(), clock=clock)
    req = _make_req(subject_id="draft-evidence-timeout", seconds_until_expiry=0.05)

    result = await asyncio.wait_for(channel.request(req), timeout=3.0)

    assert result.reason == "timeout"  # noqa: S101 pytest assertion
    assert result.evidence is not None  # noqa: S101 pytest assertion
    assert result.evidence.approver_id is None  # noqa: S101 pytest assertion
    assert result.evidence.channel == "web"  # noqa: S101 pytest assertion
    assert result.evidence.presented_at == _CLOCK_START  # noqa: S101 pytest assertion
    assert result.evidence.presented_payload_hash == presented_payload_hash(req)  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_request_blocks_until_resolve() -> None:
    bus = SessionEventBus()
    principal_id = new_principal_id()
    channel = _channel(bus, principal_id)
    req = _make_req()

    # Fire request in background; it should block waiting for resolve().
    task = asyncio.ensure_future(channel.request(req))
    await asyncio.sleep(0)  # yield so the coroutine starts
    assert not task.done()  # noqa: S101 pytest assertion

    # Now resolve it.
    resolved = channel.resolve(req.subject_id, approved=True)
    assert resolved is True  # noqa: S101 pytest assertion

    result = await asyncio.wait_for(task, timeout=2.0)
    assert result.approved is True  # noqa: S101 pytest assertion
    assert result.reason == "approved"  # noqa: S101 pytest assertion
    assert result.approver == "web-user"  # noqa: S101 pytest assertion
    assert result.approver_id == principal_id  # noqa: S101 pytest assertion
    assert result.channel == "web"  # noqa: S101 pytest assertion


def test_resolve_rejects_client_supplied_approver() -> None:
    """Invariant 2: no approver value can be passed in from the request surface."""
    channel = _channel(SessionEventBus())
    with pytest.raises(TypeError):
        channel.resolve("draft-x", approved=True, approver="mallory")  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_request_publishes_pending_confirmation_event() -> None:
    bus = SessionEventBus()
    channel = _channel(bus)
    req = _make_req(subject_id="draft-pub-test")

    # Subscribe BEFORE calling request so we don't miss the event.
    received: list[dict] = []

    async def _collect() -> None:
        async for row in bus.subscribe(_SESSION):
            received.append(row)
            break

    collector = asyncio.ensure_future(_collect())
    await asyncio.sleep(0)

    # Kick off request (it will publish and then block).
    request_task = asyncio.ensure_future(channel.request(req))
    await asyncio.sleep(0)

    # The collector should now have received the pending_confirmation event.
    await asyncio.wait_for(collector, timeout=2.0)

    assert len(received) == 1  # noqa: S101 pytest assertion
    ev = received[0]
    assert ev["kind"] == "pending_confirmation"  # noqa: S101 pytest assertion
    assert ev["subject_id"] == "draft-pub-test"  # noqa: S101 pytest assertion
    assert ev["subject_kind"] == "draft"  # noqa: S101 pytest assertion
    assert "summary" in ev  # noqa: S101 pytest assertion
    assert "fingerprint" in ev  # noqa: S101 pytest assertion
    assert "expires_at" in ev  # noqa: S101 pytest assertion

    # Clean up
    channel.resolve(req.subject_id, approved=False)
    await asyncio.wait_for(request_task, timeout=2.0)


@pytest.mark.asyncio
async def test_pending_confirmation_summary_is_passed_through_verbatim() -> None:
    """The modal renders the multi-line route summary exactly as the tool built it."""
    bus = SessionEventBus()
    channel = _channel(bus)
    summary = (
        "Confirm UberX — ~5 min?\n"
        "Pickup: 1 Market St (37.79000, -122.39000)\n"
        "Dropoff: SFO Terminal 2 (37.61640, -122.38530)\n"
        "Pickup time: now\n"
        "Party size: 2\n"
        "Price: $15.05 USD"
    )
    req = _make_req(subject_id="draft-multiline").model_copy(update={"summary": summary})

    with bus.open(_SESSION) as tab:
        task = asyncio.ensure_future(channel.request(req))
        await await_pending(channel)
        event = await asyncio.wait_for(anext(tab), timeout=2.0)
        assert event["kind"] == "pending_confirmation"  # noqa: S101 pytest assertion
        assert event["summary"] == summary  # noqa: S101 pytest assertion
        assert channel.pending_events()[0]["summary"] == summary  # noqa: S101 pytest assertion
        channel.resolve(req.subject_id, approved=False)
        await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
async def test_request_returns_declined_on_resolve_false() -> None:
    bus = SessionEventBus()
    channel = _channel(bus)
    req = _make_req(subject_id="draft-decline")

    task = asyncio.ensure_future(channel.request(req))
    await asyncio.sleep(0)

    channel.resolve(req.subject_id, approved=False)
    result = await asyncio.wait_for(task, timeout=2.0)

    assert result.approved is False  # noqa: S101 pytest assertion
    assert result.reason == "declined"  # noqa: S101 pytest assertion
    assert result.approved_at is None  # noqa: S101 pytest assertion
    assert result.approver_id is None  # noqa: S101 pytest assertion
    assert result.channel == "web"  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_request_returns_timeout_on_expiry() -> None:
    bus = SessionEventBus()
    channel = _channel(bus)
    # Set expires_at very close in the future so the wait_for fires immediately.
    req = _make_req(subject_id="draft-timeout", seconds_until_expiry=0.05)

    result = await asyncio.wait_for(channel.request(req), timeout=3.0)

    assert result.approved is False  # noqa: S101 pytest assertion
    assert result.reason == "timeout"  # noqa: S101 pytest assertion
    assert result.approved_at is None  # noqa: S101 pytest assertion
    assert result.approver_id is None  # noqa: S101 pytest assertion
    assert result.channel == "web"  # noqa: S101 pytest assertion


async def test_two_subscribers_both_see_pending_confirmation_and_one_approval_resolves() -> None:
    """Fan-out widens who *sees* a prompt, never who decides: one resolve wins."""
    bus = SessionEventBus()
    principal_id = new_principal_id()
    channel = _channel(bus, principal_id)
    req = _make_req(subject_id="draft-two-tabs")

    with bus.open(_SESSION) as tab_a, bus.open(_SESSION) as tab_b:
        task = asyncio.ensure_future(channel.request(req))
        await await_pending(channel)

        for tab in (tab_a, tab_b):
            event = await asyncio.wait_for(anext(tab), timeout=2.0)
            assert event["kind"] == "pending_confirmation"  # noqa: S101 pytest assertion
            assert event["subject_id"] == "draft-two-tabs"  # noqa: S101 pytest assertion

        assert channel.resolve(req.subject_id, approved=True) is True  # noqa: S101 pytest assertion
        assert channel.resolve(req.subject_id, approved=True) is False  # noqa: S101 pytest assertion

        result = await asyncio.wait_for(task, timeout=2.0)
        assert result.approved is True  # noqa: S101 pytest assertion
        assert result.approver_id == principal_id  # noqa: S101 pytest assertion


async def test_pending_events_cleared_on_resolve_and_timeout() -> None:
    bus = SessionEventBus()
    channel = _channel(bus)
    assert channel.pending_events() == []  # noqa: S101 pytest assertion

    req = _make_req(subject_id="draft-replay")
    task = asyncio.ensure_future(channel.request(req))
    await await_pending(channel)

    events = channel.pending_events()
    assert [e["subject_id"] for e in events] == ["draft-replay"]  # noqa: S101 pytest assertion
    assert events[0]["kind"] == "pending_confirmation"  # noqa: S101 pytest assertion
    events[0]["subject_id"] = "tampered"  # a copy: the channel's record is untouched
    assert channel.pending_events()[0]["subject_id"] == "draft-replay"  # noqa: S101 pytest assertion

    channel.resolve(req.subject_id, approved=False)
    assert channel.pending_events() == []  # noqa: S101 pytest assertion
    await asyncio.wait_for(task, timeout=2.0)

    timed_out = _make_req(subject_id="draft-replay-timeout", seconds_until_expiry=0.05)
    result = await asyncio.wait_for(channel.request(timed_out), timeout=3.0)
    assert result.reason == "timeout"  # noqa: S101 pytest assertion
    assert channel.pending_events() == []  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_runtime_checkable_protocol_match() -> None:
    bus = SessionEventBus()
    channel = _channel(bus)
    assert isinstance(channel, ConfirmationChannel)  # noqa: S101 pytest assertion
