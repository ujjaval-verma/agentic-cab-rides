"""Token-lean pytest output, enabled with ``--lean``.

Replaces pytest's terminal reporter with one that prints nothing while tests
run, then one ``FAILED nodeid - message`` line per failure and a single summary
line. No progress dots, header, tracebacks, warnings or plugin summaries.

Without ``--lean`` this module does nothing, so default output is unchanged.
"""

from __future__ import annotations

import time
from collections import Counter
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from _pytest._io import TerminalWriter

LEAN_OPTION = "--lean"


def add_lean_option(parser: pytest.Parser) -> None:
    parser.addoption(
        LEAN_OPTION,
        action="store_true",
        default=False,
        help="one line per failure plus a one-line summary; no progress or tracebacks",
    )


def _first_line(report: pytest.TestReport | pytest.CollectReport) -> str:
    """The failure's headline.

    With a crash message, its first line. Without one (collection errors, fixture
    lookup errors) the real cause is at the end of the report: the last
    ``E   ...`` line, else the last non-empty line.
    """
    crash = getattr(report.longrepr, "reprcrash", None)
    message = getattr(crash, "message", None)
    if message:
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        return lines[0] if lines else ""
    lines = [line.rstrip() for line in str(report.longrepr or "").splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("E ")]
    pick = errors[-1] if errors else (lines[-1] if lines else "")
    return pick.removeprefix("E").strip()


class LeanReporter:
    """Collects outcomes silently and prints the compact report at session end."""

    def __init__(self, writer: TerminalWriter) -> None:
        # pytest's assertion-diff code reaches the writer through the plugin
        # registered as "terminalreporter" (`config.get_terminal_writer`), so
        # this reporter takes that name and keeps `_tw`.
        self._tw = writer
        self._counts: Counter[str] = Counter()
        self._failures: list[str] = []
        self._started = time.monotonic()

    def _record_failure(self, kind: str, report: pytest.TestReport | pytest.CollectReport) -> None:
        self._counts[kind] += 1
        message = _first_line(report)
        suffix = f" - {message}" if message else ""
        self._failures.append(f"{kind.upper()} {report.nodeid}{suffix}")

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self._record_failure("error", report)
        elif report.skipped:
            self._counts["skipped"] += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call":
            if report.failed:
                self._record_failure("failed", report)
            elif report.skipped:
                self._counts["skipped"] += 1
            else:
                self._counts["passed"] += 1
        elif report.failed:
            self._record_failure("error", report)
        elif report.when == "setup" and report.skipped:
            self._counts["skipped"] += 1

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self._counts["deselected"] += len(items)

    def _summary(self) -> str:
        order = ("failed", "passed", "skipped", "deselected", "error")
        parts = [f"{self._counts[key]} {key}" for key in order if self._counts[key]]
        elapsed = time.monotonic() - self._started
        return f"{', '.join(parts) or 'no tests ran'} in {elapsed:.2f}s"

    def pytest_sessionfinish(self) -> None:
        for line in self._failures:
            self._tw.line(line)
        self._tw.line(self._summary())


def configure_lean(config: pytest.Config) -> None:
    """Swap the default reporter for the lean one when ``--lean`` is given.

    Must run after pytest's own terminal plugin registered its reporter, so
    callers hook it with ``trylast=True``.
    """
    if not config.getoption("lean", default=False):
        return
    writer = config.get_terminal_writer()
    manager = config.pluginmanager
    default = manager.get_plugin("terminalreporter")
    if default is not None:
        manager.unregister(default)
    manager.register(LeanReporter(writer), "terminalreporter")
