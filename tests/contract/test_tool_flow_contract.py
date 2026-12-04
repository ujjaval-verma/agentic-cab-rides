"""Tool-level contract: discover → prepare → confirm for every registered provider.

The tools own persistence, so a draft from any provider must be found by
`confirm_booking`, whether or not the provider knows about SQLite.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.core.fingerprint import fingerprint
from agentic_cab.core.ports import BookingProvider, CostMeter
from agentic_cab.core.types import Intent
from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
from agentic_cab.tools.discover import discover_options
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from tests._fakes import ALLOW_ALL, CapturingChannel, seed_stops

ProviderFixture = tuple[BookingProvider, Callable[[], Intent]]


@dataclass(frozen=True)
class _EndState:
    status: str
    reason: str | None
    kinds: list[str]
    gate_requests: int


# One entry per registered provider, keyed by `provider.name`.
_END_STATES: dict[str, _EndState] = {
    "uber-sim": _EndState(
        status="confirmed",
        reason=None,
        kinds=["requested", "verified", "executed", "outcome"],
        gate_requests=1,
    ),
    # confirm_booking accepts ride intents only, so an appointment stops before the gate.
    "mock_appointment": _EndState(
        status="rejected",
        reason="intent_snapshot_missing_or_unsupported",
        kinds=["requested", "verified", "outcome"],
        gate_requests=0,
    ),
}


@pytest.fixture
def store(tmp_path: Path) -> SqliteStateStore:
    s = SqliteStateStore(db_path=tmp_path / "state.db")
    s.apply_schema()
    return s


@pytest.fixture
def log(tmp_path: Path) -> JSONLActionLog:
    return JSONLActionLog(log_dir=tmp_path / "logs")


async def _discover(
    provider: BookingProvider,
    intent_factory: Callable[[], Intent],
    log: JSONLActionLog,
    clock: FrozenClock,
) -> str:
    """First option_id, through the tool where it supports the provider's intent kind."""
    if "ride" not in provider.supported_intent_kinds:
        return (await provider.discover(intent_factory()))[0].option_id
    ledger = GeocodeLedger()
    result = await discover_options(
        seed_stops(ledger),
        provider=provider,
        ledger=ledger,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    return result["options"][0]["option_id"]


@pytest.mark.contract
@pytest.mark.asyncio
async def test_discover_prepare_confirm_through_the_tools(
    provider_fixture: ProviderFixture,
    store: SqliteStateStore,
    log: JSONLActionLog,
    clock: FrozenClock,
    meter: CostMeter,
) -> None:
    provider, intent_factory = provider_fixture
    expected = _END_STATES[provider.name]
    option_id = await _discover(provider, intent_factory, log, clock)

    prepared = await prepare_booking(
        PrepareArgs(option_id=option_id),
        provider=provider,
        store=store,
        log=log,
        clock=clock,
        session_id="S",
        turn_id="T",
    )
    draft = store.get_draft(prepared["draft_id"])
    assert draft is not None  # noqa: S101 pytest assertion
    assert fingerprint(draft.option_snapshot) == draft.fingerprint  # noqa: S101 pytest assertion

    channel = CapturingChannel(clock)
    result = await confirm_booking(
        ConfirmArgs(draft_id=draft.draft_id),
        provider=provider,
        store=store,
        log=log,
        policy=ALLOW_ALL,
        channel=channel,
        clock=clock,
        meter=meter,
        session_id="S",
        turn_id="T",
    )

    rows = [r for r in log.read("S") if r["action_id"] == result["action_id"]]
    assert [r["kind"] for r in rows] == expected.kinds  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["draft_found"] is True  # noqa: S101 pytest assertion
    assert rows[1]["checks"]["fingerprint_match"] is True  # noqa: S101 pytest assertion
    assert result["status"] == expected.status  # noqa: S101 pytest assertion
    assert result.get("reason") == expected.reason  # noqa: S101 pytest assertion
    assert len(channel.captured) == expected.gate_requests  # noqa: S101 pytest assertion
    booked = [b.draft_id for b in store.list_active_bookings()]
    assert booked == ([draft.draft_id] if expected.status == "confirmed" else [])  # noqa: S101 pytest assertion


@pytest.mark.contract
@pytest.mark.asyncio
async def test_unknown_draft_is_rejected_before_the_provider(
    provider_fixture: ProviderFixture,
    store: SqliteStateStore,
    log: JSONLActionLog,
    clock: FrozenClock,
    meter: CostMeter,
) -> None:
    provider, _ = provider_fixture
    channel = CapturingChannel(clock)

    with patch.object(provider, "confirm") as confirm_spy:
        result = await confirm_booking(
            ConfirmArgs(draft_id="nonexistent-draft-id-xyz"),
            provider=provider,
            store=store,
            log=log,
            policy=ALLOW_ALL,
            channel=channel,
            clock=clock,
            meter=meter,
            session_id="S",
            turn_id="T",
        )

    assert result["status"] == "rejected"  # noqa: S101 pytest assertion
    assert result["reason"] == "unknown draft"  # noqa: S101 pytest assertion
    confirm_spy.assert_not_called()
    assert channel.captured == []  # noqa: S101 pytest assertion
