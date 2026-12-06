"""Tests for core/fingerprint.py — CLAUDE.md invariant 3."""

from datetime import UTC, datetime
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from agentic_cab.core.fingerprint import canonical_json, fingerprint, presented_payload_hash
from agentic_cab.core.ports import ConfirmationRequest, confirmation_evidence
from agentic_cab.core.types import Money, Option, RideOptionDetails, RideRoute, RouteStop

# Pinned sha256 digest of _opt(). If this breaks because Pydantic changed serialization,
# update the pin AND decide whether existing stored fingerprints need migrating.
# Re-pinned when RideOptionDetails gained `route` (the confirmation summary is built from
# the fingerprinted snapshot), and again when it gained `surge_multiplier` (policy reads it
# from the same snapshot). Stored drafts from before each change no longer verify; drafts
# live for minutes, so no migration is needed.
_OPT_PINNED_DIGEST = "d434597799e1d9c1142c9da2fd9705ac6f5f137a69c2bf8ca41e43c729c5fe78"


def _route() -> RideRoute:
    return RideRoute(
        pickup=RouteStop(formatted="1 Market St, San Francisco", lat=37.79, lng=-122.39),
        dropoff=RouteStop(formatted="SFO Terminal 2", lat=37.6164, lng=-122.3853),
        when=datetime(2026, 5, 19, 12, 30, tzinfo=UTC),
        party_size=2,
    )


def _opt() -> Option:
    return Option(
        option_id="opt-1",
        provider="uber-sim",
        title="UberX",
        price=Money(amount_cents=1500, currency="USD"),
        eta_seconds=180,
        when=None,
        details=RideOptionDetails(vehicle_class="uberx", capacity=4, route=_route()),
        provider_metadata={"zone": "SF-1"},
        expires_at=datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
    )


def test_fingerprint_is_64_hex():
    fp = fingerprint(_opt())
    assert len(fp) == 64  # noqa: S101 pytest assertion
    assert all(c in "0123456789abcdef" for c in fp)  # noqa: S101 pytest assertion


def test_fingerprint_changes_on_price_mutation():
    a = _opt()
    b = a.model_copy(update={"price": Money(amount_cents=9999, currency="USD")})
    assert fingerprint(a) != fingerprint(b)  # noqa: S101 pytest assertion


def test_fingerprint_changes_on_route_mutation():
    """The route is in the fingerprinted snapshot, so a swapped dropoff is a mismatch."""
    a = _opt()
    assert isinstance(a.details, RideOptionDetails)  # noqa: S101 pytest assertion
    assert a.details.route is not None  # noqa: S101 pytest assertion
    evil = RouteStop(formatted="Somewhere Else", lat=37.0, lng=-122.0)
    route_b = a.details.route.model_copy(update={"dropoff": evil})
    b = a.model_copy(update={"details": a.details.model_copy(update={"route": route_b})})
    assert fingerprint(a) != fingerprint(b)  # noqa: S101 pytest assertion


def test_fingerprint_changes_on_surge_multiplier_mutation() -> None:
    a = _opt()
    details = a.details.model_copy(update={"surge_multiplier": Decimal("2.5")})
    assert fingerprint(a) != fingerprint(a.model_copy(update={"details": details}))  # noqa: S101 pytest assertion


def test_canonical_json_is_dict_order_independent():
    d1 = {"a": 1, "b": {"x": 2, "y": 3}}
    d2 = {"b": {"y": 3, "x": 2}, "a": 1}
    assert canonical_json(d1) == canonical_json(d2)  # noqa: S101 pytest assertion


@given(
    st.dictionaries(
        st.text(min_size=1, max_size=8),
        st.one_of(st.integers(), st.text(max_size=20), st.booleans()),
        min_size=0,
        max_size=8,
    )
)
def test_canonical_json_stable_under_key_permutation(d: dict) -> None:
    # Build a structurally identical dict by walking items in a different order.
    # This proves canonical_json depends only on key/value content, not insertion order.
    items = list(d.items())
    reordered = dict(reversed(items))
    a = canonical_json(d)
    b = canonical_json(reordered)
    assert a == b  # noqa: S101 pytest assertion


def test_fingerprint_value_equality_across_instances() -> None:
    """Two independently constructed value-equal Options must hash identically."""
    a = _opt()
    b = _opt()
    assert fingerprint(a) == fingerprint(b)  # noqa: S101 pytest assertion


def test_fingerprint_pinned_digest() -> None:
    """Pinned digest of the _opt() fixture catches Pydantic-version drift in model_dump.

    If this test breaks because Pydantic changed serialization, update the pin AND
    decide whether existing stored fingerprints need migrating.
    """
    assert fingerprint(_opt()) == _OPT_PINNED_DIGEST  # noqa: S101 pytest assertion


def test_fingerprint_survives_json_round_trip() -> None:
    """Round-tripping an Option through JSON must preserve the fingerprint.

    Catches datetime parse-back divergence (e.g. tzinfo representation changes).
    """
    opt = _opt()
    parsed = Option.model_validate_json(opt.model_dump_json())
    assert fingerprint(opt) == fingerprint(parsed)  # noqa: S101 pytest assertion


def _request(**overrides: object) -> ConfirmationRequest:
    fields: dict[str, object] = {
        "subject_id": "01J000000000000000000DRAFT",
        "subject_kind": "draft",
        "summary": "Book UberX for 15.00 USD",
        "fingerprint": "f" * 64,
        "displayed_price": {"amount_cents": 1500, "currency": "USD"},
        "expires_at": datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
    }
    fields.update(overrides)
    return ConfirmationRequest.model_validate(fields)


def test_presented_payload_hash_is_64_hex_and_stable_across_key_order() -> None:
    a = _request()
    b = _request(displayed_price={"currency": "USD", "amount_cents": 1500})
    digest = presented_payload_hash(a)
    assert len(digest) == 64  # noqa: S101 pytest assertion
    assert digest == presented_payload_hash(b)  # noqa: S101 pytest assertion


def test_presented_payload_hash_changes_with_displayed_price() -> None:
    assert presented_payload_hash(_request()) != presented_payload_hash(  # noqa: S101 pytest assertion
        _request(displayed_price=Money(amount_cents=1501, currency="USD"))
    )


def test_presented_payload_hash_changes_with_summary() -> None:
    a = _request()
    b = _request(summary="Book UberX for 15.00 USD\nPolicy: over the per-ride spend cap")
    assert presented_payload_hash(a) != presented_payload_hash(b)  # noqa: S101 pytest assertion


def test_presented_payload_hash_changes_with_fingerprint() -> None:
    assert presented_payload_hash(_request()) != presented_payload_hash(  # noqa: S101 pytest assertion
        _request(fingerprint="e" * 64)
    )


def test_confirmation_evidence_binds_to_the_request() -> None:
    req = _request()
    at = datetime(2026, 5, 19, 11, 0, tzinfo=UTC)
    evidence = confirmation_evidence(
        req,
        presented_at=at,
        decided_at=at,
        channel="scripted",
        approver_id="scripted",
    )
    assert evidence.option_fingerprint == req.fingerprint  # noqa: S101 pytest assertion
    assert evidence.displayed_price == req.displayed_price  # noqa: S101 pytest assertion
    assert evidence.presented_payload_hash == presented_payload_hash(req)  # noqa: S101 pytest assertion
    assert evidence.presented_at == at  # noqa: S101 pytest assertion
    assert evidence.decided_at == at  # noqa: S101 pytest assertion
    assert evidence.channel == "scripted"  # noqa: S101 pytest assertion
    assert evidence.approver_id == "scripted"  # noqa: S101 pytest assertion


def test_canonical_json_nfc_normalises_strings() -> None:
    """NFC and NFD representations of the same string must produce the same JSON."""
    nfc = "Café"  # é precomposed (NFC)
    nfd = "Café"  # e + combining acute (NFD)
    assert canonical_json({"name": nfc}) == canonical_json({"name": nfd})  # noqa: S101 pytest assertion
