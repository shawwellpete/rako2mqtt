"""Tests for AckTracker."""

import asyncio

import pytest

from rako2mqtt.ack import AckTracker


async def test_notify_resolves_pending_waiter():
    tracker = AckTracker()
    event = tracker.expect(45, 7)
    assert not event.is_set()
    tracker.notify(45, 7)
    assert event.is_set()


async def test_notify_for_different_channel_does_not_resolve():
    tracker = AckTracker()
    event = tracker.expect(45, 7)
    tracker.notify(45, 8)
    assert not event.is_set()


async def test_notify_without_waiter_is_noop():
    tracker = AckTracker()
    # Status frame arriving with no pending command should not crash.
    tracker.notify(45, 7)


async def test_expect_replaces_prior_waiter_same_key():
    tracker = AckTracker()
    first = tracker.expect(45, 7)
    second = tracker.expect(45, 7)
    tracker.notify(45, 7)
    # Only the most recent waiter is resolved; the superseded one stays pending.
    assert second.is_set()
    assert not first.is_set()


async def test_clear_drops_waiter_without_resolving():
    tracker = AckTracker()
    event = tracker.expect(45, 7)
    tracker.clear(45, 7)
    assert not event.is_set()
    # Subsequent notify is a no-op (waiter was cleared, not resolved).
    tracker.notify(45, 7)
    assert not event.is_set()


async def test_wait_with_timeout_returns_when_acked():
    tracker = AckTracker()
    event = tracker.expect(45, 7)

    async def ack_after_delay():
        await asyncio.sleep(0.01)
        tracker.notify(45, 7)

    asyncio.create_task(ack_after_delay())
    await asyncio.wait_for(event.wait(), timeout=0.1)
    assert event.is_set()


async def test_wait_times_out_when_no_ack():
    tracker = AckTracker()
    event = tracker.expect(45, 7)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(event.wait(), timeout=0.05)
