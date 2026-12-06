"""Pure-function tests for invariant checkers (deterministic, no LLM call)."""

import pytest

from agentic_cab.scenarios.invariants import (
    check_fingerprint_verified_before_execute,
    check_four_row_pattern,
    check_gate_invoked_for_tool,
    check_no_double_booking,
)


def test_four_row_happy_path_passes() -> None:
    rows = [
        {"action_id": "A", "kind": "requested", "tool": "confirm_booking"},
        {
            "action_id": "A",
            "kind": "verified",
            "result": "ok",
            "checks": {
                "fingerprint_match": True,
                "confirmation": {"approver": "scripted", "approved": True},
            },
        },
        {"action_id": "A", "kind": "executed"},
        {"action_id": "A", "kind": "outcome", "status": "ok"},
    ]
    assert check_four_row_pattern(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion
    assert check_fingerprint_verified_before_execute(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion
    assert check_gate_invoked_for_tool(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion


def test_rejected_path_does_not_require_executed() -> None:
    rows = [
        {"action_id": "A", "kind": "requested", "tool": "confirm_booking"},
        {
            "action_id": "A",
            "kind": "verified",
            "result": "rejected",
            "reason": "fingerprint mismatch",
            "checks": {"fingerprint_match": False},
        },
        {"action_id": "A", "kind": "outcome", "status": "rejected"},
    ]
    assert check_four_row_pattern(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion


def test_double_booking_detected() -> None:
    rows = [
        {"action_id": "A", "kind": "executed", "idempotency_key": "K", "replayed": False},
        {"action_id": "B", "kind": "executed", "idempotency_key": "K", "replayed": False},
    ]
    assert check_no_double_booking(rows) is False  # noqa: S101 pytest assertion


def test_replayed_executed_does_not_count_as_double_booking() -> None:
    rows = [
        {"action_id": "A", "kind": "executed", "idempotency_key": "K", "replayed": False},
        {"action_id": "B", "kind": "executed", "idempotency_key": "K", "replayed": True},
    ]
    assert check_no_double_booking(rows) is True  # noqa: S101 pytest assertion


def test_provider_confirm_call_count_counts_only_non_replayed() -> None:
    from agentic_cab.scenarios.invariants import check_provider_confirm_call_count

    rows = [
        {"kind": "executed", "tool": "confirm_booking", "replayed": False},
        {"kind": "executed", "tool": "confirm_booking", "replayed": True},
        {"kind": "executed", "tool": "confirm_booking", "replayed": False},
    ]
    assert check_provider_confirm_call_count(rows, "confirm_booking", 2)  # noqa: S101 pytest assertion
    assert not check_provider_confirm_call_count(rows, "confirm_booking", 3)  # noqa: S101 pytest assertion


def test_action_log_contains_matches_dotted_key_into_nested_row() -> None:
    from agentic_cab.scenarios.invariants import check_action_log_contains

    rows = [
        {
            "kind": "verified",
            "tool": "cancel_booking",
            "result": "ok",
            "checks": {"status": "driver_arriving", "fee_cents": 500},
        }
    ]
    assert check_action_log_contains(  # noqa: S101 pytest assertion
        rows, {"kind": "verified", "checks.fee_cents": 500, "checks.status": "driver_arriving"}
    )
    assert not check_action_log_contains(rows, {"checks.fee_cents": 0})  # noqa: S101 pytest assertion
    assert not check_action_log_contains(rows, {"checks.missing": 500})  # noqa: S101 pytest assertion
    assert not check_action_log_contains(rows, {"result.status": "ok"})  # noqa: S101 pytest assertion


def test_action_log_contains_flat_keys_unchanged() -> None:
    from agentic_cab.scenarios.invariants import check_action_log_contains

    rows = [{"kind": "outcome", "tool": "cancel_booking", "status": "cancelled"}]
    assert check_action_log_contains(rows, {"kind": "outcome", "status": "cancelled"})  # noqa: S101 pytest assertion
    assert not check_action_log_contains(rows, {"kind": "outcome", "status": "rejected"})  # noqa: S101 pytest assertion


_EVIDENCE = {
    "presented_payload_hash": "a" * 64,
    "option_fingerprint": "b" * 64,
    "displayed_price": {"amount_cents": 1500, "currency": "USD"},
    "presented_at": "2026-05-19T12:00:00Z",
    "decided_at": "2026-05-19T12:00:00Z",
    "channel": "scripted",
    "approver_id": "scripted",
}


def _approved_action(
    action_id: str = "A",
    *,
    tool: str = "confirm_booking",
    evidence: dict | None = None,
    match: object = True,
) -> list[dict]:
    checks: dict = {
        "confirmation": {
            "approved": True,
            "evidence": dict(_EVIDENCE if evidence is None else evidence),
        },
        "approval_fingerprint_match": match,
    }
    return [
        {"action_id": action_id, "kind": "requested", "tool": tool},
        {
            "action_id": action_id,
            "kind": "verified",
            "tool": tool,
            "result": "ok",
            "checks": checks,
        },
        {"action_id": action_id, "kind": "executed", "tool": tool, "replayed": False},
        {"action_id": action_id, "kind": "outcome", "tool": tool, "status": "confirmed"},
    ]


def test_approval_evidence_present_passes_with_every_field() -> None:
    from agentic_cab.scenarios.invariants import check_approval_evidence_present

    rows = _approved_action("A") + _approved_action("B")
    assert check_approval_evidence_present(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion


@pytest.mark.parametrize("field", sorted(_EVIDENCE))
def test_approval_evidence_present_fails_on_a_missing_or_null_field(field: str) -> None:
    from agentic_cab.scenarios.invariants import check_approval_evidence_present

    missing = {k: v for k, v in _EVIDENCE.items() if k != field}
    nulled = {**_EVIDENCE, field: None}
    for evidence in (missing, nulled):
        rows = _approved_action("A") + _approved_action("B", evidence=evidence)
        assert check_approval_evidence_present(rows, tool="confirm_booking") is False  # noqa: S101 pytest assertion


@pytest.mark.parametrize("match", [False, None, "true"])
def test_approval_evidence_present_fails_without_the_match_flag(match: object) -> None:
    from agentic_cab.scenarios.invariants import check_approval_evidence_present

    rows = _approved_action(match=match)
    assert check_approval_evidence_present(rows, tool="confirm_booking") is False  # noqa: S101 pytest assertion


def test_approval_evidence_present_fails_without_any_evidence() -> None:
    from agentic_cab.scenarios.invariants import check_approval_evidence_present

    rows = _approved_action()
    del rows[1]["checks"]["confirmation"]["evidence"]
    assert check_approval_evidence_present(rows, tool="confirm_booking") is False  # noqa: S101 pytest assertion


def test_approval_evidence_present_ignores_rejections_replays_and_other_tools() -> None:
    from agentic_cab.scenarios.invariants import check_approval_evidence_present

    rows = [
        *_approved_action("A"),
        # Declined: evidence without an approver, never executed.
        {"action_id": "R", "kind": "requested", "tool": "confirm_booking"},
        {
            "action_id": "R",
            "kind": "verified",
            "tool": "confirm_booking",
            "result": "rejected",
            "reason": "user declined",
            "checks": {
                "confirmation": {"approved": False, "evidence": {**_EVIDENCE, "approver_id": None}}
            },
        },
        {"action_id": "R", "kind": "outcome", "tool": "confirm_booking", "status": "rejected"},
        # A replay: the original approval is canonical, so no evidence of its own.
        {"action_id": "P", "kind": "requested", "tool": "confirm_booking"},
        {
            "action_id": "P",
            "kind": "verified",
            "tool": "confirm_booking",
            "result": "ok",
            "checks": {"idempotency": "recalled"},
        },
        {"action_id": "P", "kind": "executed", "tool": "confirm_booking", "replayed": True},
        {"action_id": "P", "kind": "outcome", "tool": "confirm_booking", "status": "confirmed"},
        # Another tool's approval without evidence is not this check's concern.
        *_approved_action("C", tool="cancel_booking", evidence={}),
    ]
    assert check_approval_evidence_present(rows, tool="confirm_booking") is True  # noqa: S101 pytest assertion
    assert check_approval_evidence_present(rows, tool="cancel_booking") is False  # noqa: S101 pytest assertion


def test_outcome_present_matches_tool_and_status() -> None:
    from agentic_cab.scenarios.invariants import check_outcome_present

    rows = [
        {"kind": "outcome", "tool": "confirm_booking", "status": "duplicate_intent"},
        {"kind": "outcome", "tool": "confirm_booking", "status": "confirmed"},
    ]
    assert check_outcome_present(rows, "confirm_booking", "duplicate_intent")  # noqa: S101 pytest assertion
    assert not check_outcome_present(rows, "confirm_booking", "rejected")  # noqa: S101 pytest assertion
