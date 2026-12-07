"""A hand-advanced monotonic clock and sleeper for Nominatim throttle tests.

Inject `clock.monotonic` and `clock.sleep` instead of patching `asyncio.sleep`,
so a throttled miss never waits for real.
"""

from __future__ import annotations


class FakeClock:
    """Monotonic seconds the test advances by hand; the sleeper advances it too."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
