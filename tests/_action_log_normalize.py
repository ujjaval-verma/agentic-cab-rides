"""Strip the per-run parts of action-log rows so two runs compare structurally.

Shared by the REPL/web parity test and the model-runtime gate parity test. What
stays is the semantic content: tools, kinds, statuses, prices, checks, approvals.
"""

from __future__ import annotations

import copy
from typing import Any

# Volatile keys that differ across every run and must be stripped before comparing.
VOLATILE_KEYS = frozenset(
    {
        "session_id",
        "action_id",
        "turn_id",
        "ts",
        # Provider-minted identifiers that are ULIDs, hence per-run.
        "draft_id",
        "option_id",
        "booking_id",
        # Derived from the above volatile IDs.
        "idempotency_key",
        "fingerprint",
        # Confirm booking outcome embeds booking_id inside "result".
        # We strip at the top level; nested stripping is handled by normalize_row.
    }
)

# Keys whose *presence* we care about but not their value (they reference volatile IDs).
VOLATILE_RESULT_KEYS = frozenset(
    {
        # Session ledger ULIDs minted by geocode_address, passed to discover_options.
        "geocode_id",
        "pickup_geocode_id",
        "dropoff_geocode_id",
        "draft_id",
        # A re-quote (price_changed) mints a fresh draft.
        "new_draft_id",
        "option_id",
        "booking_id",
        "fingerprint",
        "idempotency_key",
    }
)

# Approval-evidence fields that change between runs, like approved_at and fingerprint.
VOLATILE_EVIDENCE_KEYS = frozenset(
    {"presented_at", "decided_at", "option_fingerprint", "presented_payload_hash"}
)


def normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    """Strip volatile keys from a log row so two runs can be compared structurally."""
    out = copy.deepcopy(row)
    for k in VOLATILE_KEYS:
        out.pop(k, None)

    # "args" for prepare_booking contains option_id (volatile).
    if "args" in out and isinstance(out["args"], dict):
        for k in VOLATILE_RESULT_KEYS:
            out["args"].pop(k, None)

    # "result" dict may embed draft_id, booking_id, fingerprint (volatile).
    if "result" in out and isinstance(out["result"], dict):
        for k in VOLATILE_RESULT_KEYS:
            out["result"].pop(k, None)
        # "options" list inside discover outcome: each option has option_id.
        if "options" in out["result"] and isinstance(out["result"]["options"], list):
            for opt in out["result"]["options"]:
                if isinstance(opt, dict):
                    opt.pop("option_id", None)

    if "checks" in out and isinstance(out["checks"], dict):
        normalize_checks(out["checks"])

    # "request" dict inside executed row embeds draft_id.
    if "request" in out and isinstance(out["request"], dict):
        for k in VOLATILE_RESULT_KEYS:
            out["request"].pop(k, None)

    # expires_at inside prepare outcome — volatile (depends on clock.now() + offset).
    # FrozenClock fixes this: it returns the same instant, so expires_at is deterministic.

    return out


def normalize_checks(checks: dict[str, Any]) -> None:
    """Strip the volatile parts of a verified row's ``checks``, in place."""
    checks.pop("fingerprint", None)
    # A re-quote mints a fresh draft ULID.
    checks.pop("new_draft_id", None)
    confirmation = checks.get("confirmation")
    if not isinstance(confirmation, dict):
        return
    # The confirmation may have an approved_at timestamp — strip it.
    confirmation.pop("approved_at", None)
    # The evidence hashes the request, which names the per-run draft ULID, and carries
    # its timestamps; the rest of it (price, channel, approver) must agree.
    evidence = confirmation.get("evidence")
    if isinstance(evidence, dict):
        for k in VOLATILE_EVIDENCE_KEYS:
            evidence.pop(k, None)


def normalize_log(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [normalize_row(r) for r in rows]
