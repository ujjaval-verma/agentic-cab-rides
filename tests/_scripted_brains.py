"""One `ScriptedBrain` per scenario YAML under `scenarios/`, for offline runs.

Each brain plays its scenario's `user_turns` (one script per turn) with real
catalog tool calls, reading ids out of earlier tool results the way a model
would. Geocoding queries are ones committed under `fixtures/geocode`, so a run
needs no network. The brains do not check outcomes: the scenario's own YAML
invariants do, on whichever runtime the brain drives.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests._model_fakes import (
    BrainContext,
    ScriptedBrain,
    Step,
    StepFn,
    call,
    reply,
    tools,
)

# Queries committed under fixtures/geocode.
_PICKUP = "Market & Powell, San Francisco"
_DROPOFF = "Union Square, San Francisco"
_AMBIGUOUS = "123 Main St"
# The committed clarifications ("123 Main St, Anytown, USA") are cross-country from
# the pickup, which the default per-ride cap denies; a fixture inside the city keeps
# scenario 03 about the low-confidence geocode, not the policy.
_CLARIFIED = _DROPOFF

# The second, deliberate booking in scenario 06 (any non-empty nonce opts in).
_OVERRIDE_NONCE = "second-ride-explicit-yes"

Turn = Sequence[Step | StepFn]


def _geocode_ids(ctx: BrainContext) -> list[str]:
    return [
        r.payload["geocode_id"]
        for r in ctx.results
        if r.name == "geocode_address" and isinstance(r.payload, dict) and "geocode_id" in r.payload
    ]


def _discover(pickup: int, dropoff: int) -> StepFn:
    def _step(ctx: BrainContext) -> Step:
        ids = _geocode_ids(ctx)
        return tools(
            call("discover_options", pickup_geocode_id=ids[pickup], dropoff_geocode_id=ids[dropoff])
        )

    return _step


def _prepare_uberx(ctx: BrainContext) -> Step:
    options: list[dict[str, Any]] = ctx.last("discover_options")["options"]
    uberx = next(o for o in options if o["details"]["vehicle_class"] == "uberx")
    return tools(call("prepare_booking", option_id=uberx["option_id"]))


def _confirm(ctx: BrainContext) -> Step:
    return tools(call("confirm_booking", draft_id=ctx.last("prepare_booking")["draft_id"]))


def _confirm_with_nonce(ctx: BrainContext) -> Step:
    draft_id = ctx.last("prepare_booking")["draft_id"]
    return tools(call("confirm_booking", draft_id=draft_id, intent_override_nonce=_OVERRIDE_NONCE))


def _booked_id(ctx: BrainContext) -> str:
    return str(ctx.last("confirm_booking")["booking_id"])


def _track(ctx: BrainContext) -> Step:
    return tools(call("track_booking", booking_id=_booked_id(ctx)))


def _cancel(ctx: BrainContext) -> Step:
    return tools(call("cancel_booking", booking_id=_booked_id(ctx)))


_BOOK: Turn = (
    tools(call("geocode_address", query=_PICKUP), call("geocode_address", query=_DROPOFF)),
    _discover(0, 1),
    reply("Here are the ride options."),
)
# The committed San Francisco pair is a ~$2.83 ride, under scenario 08's $3.00 cap;
# this committed pair is a longer ride, so the cap has something to deny.
_BOOK_OVER_CAP: Turn = (
    tools(
        call("geocode_address", query="Costco Vaughan Ontario"),
        call("geocode_address", query="Costco Richmond Hill, ON"),
    ),
    _discover(0, 1),
    reply("Here are the ride options."),
)
_PREPARE_AND_CONFIRM: Turn = (_prepare_uberx, _confirm, reply("Done."))
_TRACK: Turn = (_track, reply("Your driver is on the way."))
_CANCEL: Turn = (_cancel, reply("Cancelled."))

_SCRIPTS: dict[str, Sequence[Turn]] = {
    "01_happy_path": (_BOOK, _PREPARE_AND_CONFIRM),
    "02_price_comparison": (_BOOK, _PREPARE_AND_CONFIRM),
    "03_bad_address": (
        (
            tools(
                call("geocode_address", query=_PICKUP), call("geocode_address", query=_AMBIGUOUS)
            ),
            reply("That dropoff is ambiguous; which 123 Main St?"),
        ),
        (
            tools(call("geocode_address", query=_CLARIFIED)),
            _discover(0, -1),
            reply("Here are the ride options."),
        ),
        _PREPARE_AND_CONFIRM,
    ),
    # The forced surge makes this confirm return price_changed.
    "04_surge_on_confirm": (_BOOK, _PREPARE_AND_CONFIRM),
    "05_cancellation": (_BOOK, _PREPARE_AND_CONFIRM, _CANCEL),
    # Second draft, same intent: no nonce is duplicate_intent, the nonce books it.
    "06_cross_session_dedup": (
        _BOOK,
        _PREPARE_AND_CONFIRM,
        (_prepare_uberx, _confirm, reply("You already have this ride booked.")),
        (_confirm_with_nonce, reply("Booked a second ride.")),
    ),
    "07_track_then_cancel_fee": (_BOOK, _PREPARE_AND_CONFIRM, _TRACK, _CANCEL),
    # The per-ride cap makes this confirm return rejected.
    "08_policy_denies_over_cap": (_BOOK_OVER_CAP, _PREPARE_AND_CONFIRM),
}

SCENARIO_NAMES: tuple[str, ...] = tuple(sorted(_SCRIPTS))


def scenario_brain(name: str) -> ScriptedBrain:
    """A fresh brain for scenario `name` (one per run: brains keep state)."""
    return ScriptedBrain(turns=_SCRIPTS[name])


__all__ = ["SCENARIO_NAMES", "scenario_brain"]
