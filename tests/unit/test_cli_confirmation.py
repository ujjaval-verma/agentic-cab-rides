"""Tests for CLIConfirmationChannel.

Structural proof: the channel reads from the configured tty_path, never from sys.stdin.
Invariant 2: every state-mutating action goes through a ConfirmationChannel; stdin cannot
inject 'y' — only the tty can approve.
"""

from __future__ import annotations

import io
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.adapters.confirmation.cli import CLIConfirmationChannel
from agentic_cab.core.fingerprint import presented_payload_hash
from agentic_cab.core.ids import new_principal_id
from agentic_cab.core.ports import ConfirmationRequest
from agentic_cab.core.types import Money

_FROZEN_NOW = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
_FAKE_FINGERPRINT = "abcdef123456789012345678"
_PRINCIPAL_ID = new_principal_id()


def _make_request() -> ConfirmationRequest:
    return ConfirmationRequest(
        subject_id="01JTEST00000000000000001",
        subject_kind="draft",
        summary="Confirm UberX from 123 Main St to 456 Oak Ave — $12.50",
        fingerprint=_FAKE_FINGERPRINT,
        displayed_price=Money(amount_cents=1250, currency="USD"),
        expires_at=datetime(2026, 5, 20, 12, 5, 0, tzinfo=UTC),
    )


def _make_clock() -> FrozenClock:
    return FrozenClock(start=_FROZEN_NOW)


class TestCLIConfirmationChannel:
    @pytest.mark.asyncio
    async def test_reads_from_tty_path_not_stdin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Structural proof (Invariant 2): stdin says 'n', tty says 'y' — channel must honor tty.

        If it passes, the channel cannot be bypassed by piping 'y' to stdin,
        which is the exact attack vector Invariant 2 guards against.
        """
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text("y\n")

        # Redirect stdin to 'n' — channel must NOT read from here.
        monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))

        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path=str(fake_tty),
        )
        result = await channel.request(_make_request())

        assert result.approved is True, (  # noqa: S101 pytest assertion
            "Channel should approve because tty contains 'y', even though stdin says 'n'. "
            "If this fails, the channel is reading from stdin — Invariant 2 is violated."
        )
        assert result.reason == "approved"  # noqa: S101 pytest assertion
        assert result.approver == "cli-tty"  # noqa: S101 pytest assertion
        assert result.approved_at == _FROZEN_NOW  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    async def test_approve_records_injected_principal_and_cli_channel(self, tmp_path: Path) -> None:
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text("y\n")
        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path=str(fake_tty),
        )
        result = await channel.request(_make_request())
        assert result.approved is True  # noqa: S101 pytest assertion
        assert result.approver_id == _PRINCIPAL_ID  # noqa: S101 pytest assertion
        assert result.channel == "cli"  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    async def test_decline_records_no_principal_and_cli_channel(self, tmp_path: Path) -> None:
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text("n\n")
        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path=str(fake_tty),
        )
        result = await channel.request(_make_request())
        assert result.approved is False  # noqa: S101 pytest assertion
        assert result.approver_id is None  # noqa: S101 pytest assertion
        assert result.channel == "cli"  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tty_input", "approver_id"), [("y\n", _PRINCIPAL_ID), ("n\n", None)])
    async def test_evidence_times_bracket_the_prompt_and_the_tty_read(
        self, monkeypatch: pytest.MonkeyPatch, tty_input: str, approver_id: str | None
    ) -> None:
        """presented_at is read before the prompt is written, decided_at after the tty read."""
        from unittest import mock

        events: list[str] = []

        class _SteppingClock(FrozenClock):
            def now(self) -> datetime:
                events.append("now")
                value = super().now()
                self.tick(timedelta(seconds=5))
                return value

        class _RecordingStderr(io.StringIO):
            def write(self, s: str) -> int:
                events.append("write")
                return super().write(s)

        fake_tty = mock.MagicMock()
        fake_tty.__enter__ = mock.Mock(return_value=fake_tty)
        fake_tty.__exit__ = mock.Mock(return_value=False)

        def _readline() -> str:
            events.append("read")
            return tty_input

        fake_tty.readline.side_effect = _readline
        monkeypatch.setattr("builtins.open", mock.Mock(return_value=fake_tty))
        monkeypatch.setattr(sys, "stderr", _RecordingStderr())

        req = _make_request()
        channel = CLIConfirmationChannel(
            clock=_SteppingClock(start=_FROZEN_NOW),
            principal_id=_PRINCIPAL_ID,
            tty_path="/dev/tty",
        )
        result = await channel.request(req)

        assert events[0] == "now"  # noqa: S101 pytest assertion
        assert "write" in events[1:]  # noqa: S101 pytest assertion
        assert events[-2:] == ["read", "now"]  # noqa: S101 pytest assertion
        evidence = result.evidence
        assert evidence is not None  # noqa: S101 pytest assertion
        assert evidence.presented_at == _FROZEN_NOW  # noqa: S101 pytest assertion
        assert evidence.decided_at == _FROZEN_NOW + timedelta(seconds=5)  # noqa: S101 pytest assertion
        assert evidence.channel == "cli"  # noqa: S101 pytest assertion
        assert evidence.presented_payload_hash == presented_payload_hash(req)  # noqa: S101 pytest assertion
        assert evidence.option_fingerprint == req.fingerprint  # noqa: S101 pytest assertion
        assert evidence.displayed_price == req.displayed_price  # noqa: S101 pytest assertion
        assert evidence.approver_id == approver_id  # noqa: S101 pytest assertion
        if result.approved:
            assert result.approved_at == evidence.decided_at  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    async def test_never_reads_os_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Invariant 8: the approver identity is the injected principal, never the OS user."""
        import getpass
        import os

        def _forbidden(*_a: object, **_k: object) -> str:
            raise AssertionError("CLI channel must not read OS identity")

        monkeypatch.setattr(getpass, "getuser", _forbidden)
        monkeypatch.setattr(os, "getlogin", _forbidden)
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text("y\n")
        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path=str(fake_tty),
        )
        result = await channel.request(_make_request())
        assert result.approver_id == _PRINCIPAL_ID  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tty_input", ["n\n", "\n", "maybe\n"])
    async def test_declines_on_non_y(self, tmp_path: Path, tty_input: str) -> None:
        """Any response that is not 'y' or 'yes' (case-insensitive) must decline."""
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text(tty_input)

        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path=str(fake_tty),
        )
        result = await channel.request(_make_request())

        assert result.approved is False  # noqa: S101 pytest assertion
        assert result.reason == "declined"  # noqa: S101 pytest assertion
        assert result.approved_at is None  # noqa: S101 pytest assertion
        assert result.approver is None  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    async def test_multiline_summary_is_written_indented_before_fingerprint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every line of the route-bearing summary reaches the terminal, indented."""
        fake_tty = tmp_path / "fake_tty"
        fake_tty.write_text("n\n")
        stderr = io.StringIO()
        monkeypatch.setattr(sys, "stderr", stderr)
        summary_lines = [
            "Confirm UberX — ~5 min?",
            "Pickup: 1 Market St (37.79000, -122.39000)",
            "Dropoff: SFO Terminal 2 (37.61640, -122.38530)",
            "Pickup time: now",
            "Party size: 2",
            "Price: $15.05 USD",
        ]
        req = _make_request().model_copy(update={"summary": "\n".join(summary_lines)})
        channel = CLIConfirmationChannel(
            clock=_make_clock(), principal_id=_PRINCIPAL_ID, tty_path=str(fake_tty)
        )
        await channel.request(req)
        written = stderr.getvalue().split("\n")
        start = written.index(f"  {summary_lines[0]}")
        expected = [f"  {line}" for line in summary_lines]
        assert written[start : start + len(expected)] == expected  # noqa: S101 pytest assertion
        assert written[start + len(expected)] == f"  Fingerprint: {_FAKE_FINGERPRINT[:12]}..."  # noqa: S101 pytest assertion

    @pytest.mark.asyncio
    async def test_raises_when_tty_unopenable(self) -> None:
        """Channel must raise OSError when tty_path cannot be opened — no silent fallback."""
        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path="/nonexistent/tty",
        )
        with pytest.raises(OSError, match=r"No such file or directory"):
            await channel.request(_make_request())

    @pytest.mark.asyncio
    async def test_eof_on_readline_returns_declined(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """EOFError on tty.readline() (disconnected tty) must produce a decline — not propagate."""
        from unittest import mock

        fake_tty = mock.MagicMock()
        fake_tty.__enter__ = mock.Mock(return_value=fake_tty)
        fake_tty.__exit__ = mock.Mock(return_value=False)
        fake_tty.readline.side_effect = EOFError

        monkeypatch.setattr("builtins.open", mock.Mock(return_value=fake_tty))

        channel = CLIConfirmationChannel(
            clock=_make_clock(),
            principal_id=_PRINCIPAL_ID,
            tty_path="/dev/tty",
        )
        result = await channel.request(_make_request())

        assert result.approved is False  # noqa: S101 pytest assertion
        assert result.reason == "declined"  # noqa: S101 pytest assertion
        assert result.approved_at is None  # noqa: S101 pytest assertion
        assert result.approver is None  # noqa: S101 pytest assertion
