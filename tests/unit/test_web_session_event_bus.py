"""Tests for SessionEventBus (web/sse.py): per-subscriber fan-out, bounded, no buffering."""

from __future__ import annotations

import asyncio

import pytest

from agentic_cab.web.sse import _QUEUE_MAX, SessionEventBus


async def _next(sub: object) -> dict:
    return await asyncio.wait_for(anext(sub), timeout=2.0)  # type: ignore[arg-type]


async def _drain(sub: object) -> list[dict]:
    """Collect rows until the subscription ends (raises on a hang)."""

    async def _collect() -> list[dict]:
        return [row async for row in sub]  # type: ignore[attr-defined]

    return await asyncio.wait_for(_collect(), timeout=2.0)


async def test_two_subscribers_on_one_session_both_receive_every_event() -> None:
    bus = SessionEventBus()
    with bus.open("sess") as tab_a, bus.open("sess") as tab_b:
        bus.publish("sess", {"seq": 1})
        bus.publish("sess", {"seq": 2})
        assert [await _next(tab_a), await _next(tab_a)] == [{"seq": 1}, {"seq": 2}]  # noqa: S101 pytest assertion
        assert [await _next(tab_b), await _next(tab_b)] == [{"seq": 1}, {"seq": 2}]  # noqa: S101 pytest assertion


async def test_two_subscribers_different_sessions_isolated() -> None:
    bus = SessionEventBus()
    with bus.open("sess-A") as sub_a, bus.open("sess-B") as sub_b:
        bus.publish("sess-A", {"kind": "a"})
        bus.publish("sess-B", {"kind": "b"})
        assert await _next(sub_a) == {"kind": "a"}  # noqa: S101 pytest assertion
        assert await _next(sub_b) == {"kind": "b"}  # noqa: S101 pytest assertion
        bus.close_session("sess-A")
        bus.close_session("sess-B")
        assert await _drain(sub_a) == []  # noqa: S101 pytest assertion
        assert await _drain(sub_b) == []  # noqa: S101 pytest assertion


def test_publish_with_no_subscribers_creates_no_entry() -> None:
    bus = SessionEventBus()
    for i in range(1000):
        bus.publish(f"unknown-{i}", {"seq": i})
    assert bus.session_count() == 0  # noqa: S101 pytest assertion


def test_closing_last_subscriber_removes_session_entry() -> None:
    bus = SessionEventBus()
    first = bus.open("sess")
    second = bus.open("sess")
    assert bus.session_count() == 1  # noqa: S101 pytest assertion
    assert bus.subscriber_count("sess") == 2  # noqa: S101 pytest assertion

    bus.close(first)
    assert bus.subscriber_count("sess") == 1  # noqa: S101 pytest assertion
    assert bus.session_count() == 1  # noqa: S101 pytest assertion

    with second:
        pass  # __exit__ closes the last subscriber
    assert bus.subscriber_count("sess") == 0  # noqa: S101 pytest assertion
    assert bus.session_count() == 0  # noqa: S101 pytest assertion


async def test_close_session_ends_iteration_and_removes_entry() -> None:
    bus = SessionEventBus()
    sub_a = bus.open("sess")
    sub_b = bus.open("sess")
    bus.publish("sess", {"seq": 1})

    bus.close_session("sess")

    assert bus.session_count() == 0  # noqa: S101 pytest assertion
    assert await _drain(sub_a) == [{"seq": 1}]  # noqa: S101 pytest assertion
    assert await _drain(sub_b) == [{"seq": 1}]  # noqa: S101 pytest assertion


async def test_close_is_idempotent() -> None:
    bus = SessionEventBus()
    sub = bus.open("sess")
    other = bus.open("sess")
    bus.close(sub)
    bus.close(sub)
    assert bus.subscriber_count("sess") == 1  # noqa: S101 pytest assertion
    assert await _drain(sub) == []  # noqa: S101 pytest assertion
    bus.close(other)
    bus.close(other)
    assert bus.session_count() == 0  # noqa: S101 pytest assertion


async def test_overflow_disconnects_only_the_slow_subscriber() -> None:
    bus = SessionEventBus()
    slow = bus.open("sess")
    fast = bus.open("sess")

    received: list[dict] = []
    for i in range(_QUEUE_MAX + 1):
        bus.publish("sess", {"seq": i})
        received.append(await _next(fast))

    assert bus.subscriber_count("sess") == 1  # noqa: S101 pytest assertion
    # The dropped subscriber ends cleanly with nothing buffered (no silent gaps).
    assert await _drain(slow) == []  # noqa: S101 pytest assertion
    # The keeping-up subscriber saw every row.
    assert [r["seq"] for r in received] == list(range(_QUEUE_MAX + 1))  # noqa: S101 pytest assertion

    bus.publish("sess", {"seq": "after"})
    assert await _next(fast) == {"seq": "after"}  # noqa: S101 pytest assertion
    bus.close(fast)
    assert bus.session_count() == 0  # noqa: S101 pytest assertion


@pytest.mark.parametrize("n_subs", [1, 3])
async def test_subscribe_wrapper_unregisters_on_close(n_subs: int) -> None:
    bus = SessionEventBus()
    gens = [bus.subscribe("sess") for _ in range(n_subs)]
    tasks = [asyncio.ensure_future(anext(g)) for g in gens]
    for _ in range(100):
        if bus.subscriber_count("sess") == n_subs:
            break
        await asyncio.sleep(0)
    bus.publish("sess", {"kind": "x"})
    assert [await asyncio.wait_for(t, timeout=2.0) for t in tasks] == [{"kind": "x"}] * n_subs  # noqa: S101 pytest assertion
    for g in gens:
        await g.aclose()
    assert bus.session_count() == 0  # noqa: S101 pytest assertion
