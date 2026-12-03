"""Pure-function tests for invariant checkers (deterministic, no LLM call)."""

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


def test_outcome_present_matches_tool_and_status() -> None:
    from agentic_cab.scenarios.invariants import check_outcome_present

    rows = [
        {"kind": "outcome", "tool": "confirm_booking", "status": "duplicate_intent"},
        {"kind": "outcome", "tool": "confirm_booking", "status": "confirmed"},
    ]
    assert check_outcome_present(rows, "confirm_booking", "duplicate_intent")  # noqa: S101 pytest assertion
    assert not check_outcome_present(rows, "confirm_booking", "rejected")  # noqa: S101 pytest assertion
