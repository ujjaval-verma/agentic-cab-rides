"""The single declaration of the seven agent tools.

Each `ToolSpec` names a tool once: its name, the description the model sees, its
args model, and the factory that binds the tool function to one session's
dependencies. Every surface (REPL, web, scenarios) builds its tool definitions
and handlers from `CATALOG`, so the three cannot drift apart.

Layer: imports only `tools/*` and `core/*` (invariant 1). Dependencies arrive
typed as ports, so any conforming adapter or test fake can be passed.

Invariant 2: the `ConfirmationChannel` reaches `confirm_booking` and
`cancel_booking` only; no other handler is given it.

Each factory looks the tool function up as a module global when the handler
runs, so a test can patch `agentic_cab.tools.catalog.<tool function>`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from agentic_cab.core.ports import (
    ActionLog,
    BookingProvider,
    Clock,
    ConfirmationChannel,
    CostMeter,
    GeocoderPort,
    PolicyPort,
    StateStore,
)
from agentic_cab.tools.cancel import DESCRIPTION as CANCEL_DESCRIPTION
from agentic_cab.tools.cancel import CancelArgs, cancel_booking
from agentic_cab.tools.confirm import DESCRIPTION as CONFIRM_DESCRIPTION
from agentic_cab.tools.confirm import ConfirmArgs, confirm_booking
from agentic_cab.tools.discover import DESCRIPTION as DISCOVER_DESCRIPTION
from agentic_cab.tools.discover import DiscoverArgs, discover_options
from agentic_cab.tools.geocode import DESCRIPTION as GEOCODE_DESCRIPTION
from agentic_cab.tools.geocode import GeocodeArgs, geocode_address
from agentic_cab.tools.geocode_ledger import GeocodeLedger
from agentic_cab.tools.list_active import DESCRIPTION as LIST_ACTIVE_DESCRIPTION
from agentic_cab.tools.list_active import ListActiveArgs, list_active_bookings
from agentic_cab.tools.prepare import DESCRIPTION as PREPARE_DESCRIPTION
from agentic_cab.tools.prepare import PrepareArgs, prepare_booking
from agentic_cab.tools.registry import pydantic_to_anthropic_tool
from agentic_cab.tools.track import DESCRIPTION as TRACK_DESCRIPTION
from agentic_cab.tools.track import TrackArgs, track_booking

ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class HandlerDeps:
    """One session's dependencies, shared by every handler built for it.

    `turn_id_ref` is a mutable one-element list: the caller writes the current
    turn's id into it, and handlers read it when they run, so handlers never
    need rebuilding per turn. `geocodes` must outlive one build (the web
    rebuilds handlers on every POST /chat), so the caller owns one per session.
    """

    sim: BookingProvider
    store: StateStore
    log: ActionLog
    clock: Clock
    policy: PolicyPort
    channel: ConfirmationChannel
    geocoder: GeocoderPort
    geocodes: GeocodeLedger
    meter: CostMeter
    session_id: str
    turn_id_ref: list[str]

    def turn_id(self) -> str:
        return self.turn_id_ref[0]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    make_handler: Callable[[HandlerDeps], ToolHandler]


def _geocode_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await geocode_address(
            GeocodeArgs(**a),
            geocoder=d.geocoder,
            ledger=d.geocodes,
            log=d.log,
            clock=d.clock,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _discover_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await discover_options(
            DiscoverArgs(**a),
            provider=d.sim,
            ledger=d.geocodes,
            log=d.log,
            clock=d.clock,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _prepare_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await prepare_booking(
            PrepareArgs(**a),
            provider=d.sim,
            store=d.store,
            log=d.log,
            clock=d.clock,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _confirm_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await confirm_booking(
            ConfirmArgs(**a),
            store=d.store,
            policy=d.policy,
            channel=d.channel,
            provider=d.sim,
            log=d.log,
            clock=d.clock,
            meter=d.meter,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _cancel_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await cancel_booking(
            CancelArgs(**a),
            store=d.store,
            policy=d.policy,
            channel=d.channel,
            provider=d.sim,
            log=d.log,
            clock=d.clock,
            meter=d.meter,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _track_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await track_booking(
            TrackArgs(**a),
            provider=d.sim,
            store=d.store,
            log=d.log,
            clock=d.clock,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


def _list_active_handler(d: HandlerDeps) -> ToolHandler:
    async def _handle(a: dict[str, Any]) -> dict[str, Any]:
        return await list_active_bookings(
            ListActiveArgs(**a),
            store=d.store,
            log=d.log,
            clock=d.clock,
            session_id=d.session_id,
            turn_id=d.turn_id(),
        )

    return _handle


CATALOG: tuple[ToolSpec, ...] = (
    ToolSpec("geocode_address", GEOCODE_DESCRIPTION, GeocodeArgs, _geocode_handler),
    ToolSpec("discover_options", DISCOVER_DESCRIPTION, DiscoverArgs, _discover_handler),
    ToolSpec("prepare_booking", PREPARE_DESCRIPTION, PrepareArgs, _prepare_handler),
    ToolSpec("confirm_booking", CONFIRM_DESCRIPTION, ConfirmArgs, _confirm_handler),
    ToolSpec("cancel_booking", CANCEL_DESCRIPTION, CancelArgs, _cancel_handler),
    ToolSpec("track_booking", TRACK_DESCRIPTION, TrackArgs, _track_handler),
    ToolSpec("list_active_bookings", LIST_ACTIVE_DESCRIPTION, ListActiveArgs, _list_active_handler),
)


def tool_defs() -> list[dict[str, Any]]:
    """The Anthropic tool definitions for every catalog entry, in catalog order."""
    return [
        pydantic_to_anthropic_tool(
            name=spec.name, description=spec.description, args_model=spec.args_model
        )
        for spec in CATALOG
    ]


def build_handlers(
    *,
    sim: BookingProvider,
    store: StateStore,
    log: ActionLog,
    clock: Clock,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    geocoder: GeocoderPort,
    geocodes: GeocodeLedger,
    meter: CostMeter,
    session_id: str,
    turn_id_ref: list[str],
) -> dict[str, ToolHandler]:
    """Bind every catalog tool to one session's dependencies, keyed by tool name."""
    deps = HandlerDeps(
        sim=sim,
        store=store,
        log=log,
        clock=clock,
        policy=policy,
        channel=channel,
        geocoder=geocoder,
        geocodes=geocodes,
        meter=meter,
        session_id=session_id,
        turn_id_ref=turn_id_ref,
    )
    return {spec.name: spec.make_handler(deps) for spec in CATALOG}
