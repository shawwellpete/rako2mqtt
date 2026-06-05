"""Coalescer behaviour: latest-wins per key, independent keys preserved."""

import asyncio

import pytest

from rako2mqtt.coalescer import Coalescer
from rako2mqtt.protocol import Command


class _RecordingSender:
    """Captures every send_many call. Optional per-call delay to simulate bridge latency."""

    def __init__(self, delay_sec: float = 0.0) -> None:
        self.calls: list[list[Command]] = []
        self._delay = delay_sec
        self.in_flight = asyncio.Event()
        self.in_flight.set()  # not in flight initially
        self._release = asyncio.Event()
        self._release.set()

    async def send_many(self, commands: list[Command]) -> None:
        self.in_flight.clear()
        if self._delay:
            await asyncio.sleep(self._delay)
        await self._release.wait()
        self.calls.append(list(commands))
        self.in_flight.set()

    def block_next_send(self) -> None:
        self._release.clear()

    def release(self) -> None:
        self._release.set()


@pytest.mark.asyncio
async def test_single_submit_is_sent():
    sender = _RecordingSender()
    coalescer = Coalescer(sender)
    worker = asyncio.create_task(coalescer.run())

    await coalescer.submit("light:kitchen_rgbw", [Command(room=41, channel=3, brightness=255)])
    await asyncio.sleep(0.02)

    assert len(sender.calls) == 1
    assert sender.calls[0][0].brightness == 255

    coalescer.stop()
    await worker


@pytest.mark.asyncio
async def test_burst_to_same_key_only_sends_latest():
    # Worker is busy on the first send (simulating a slow bridge). Many more
    # submits arrive for the same key. Only the most recent one should be sent.
    sender = _RecordingSender()
    coalescer = Coalescer(sender)
    worker = asyncio.create_task(coalescer.run())

    sender.block_next_send()
    await coalescer.submit("light:kitchen_rgbw", [Command(room=41, channel=3, brightness=10)])
    # let the worker pick it up and enter send_many
    await asyncio.sleep(0.01)

    # flood with newer values while the worker is blocked inside send_many
    for level in (50, 100, 150, 200, 250):
        await coalescer.submit(
            "light:kitchen_rgbw", [Command(room=41, channel=3, brightness=level)]
        )

    # release the in-flight send and let the worker drain
    sender.release()
    await asyncio.sleep(0.05)

    # Two calls total: the initial (10) and the latest after the burst (250).
    # Everything in between (50, 100, 150, 200) is coalesced away.
    assert len(sender.calls) == 2
    assert sender.calls[0][0].brightness == 10
    assert sender.calls[1][0].brightness == 250

    coalescer.stop()
    await worker


@pytest.mark.asyncio
async def test_different_keys_dont_coalesce():
    sender = _RecordingSender()
    coalescer = Coalescer(sender)
    worker = asyncio.create_task(coalescer.run())

    sender.block_next_send()
    await coalescer.submit("light:a", [Command(room=41, channel=3, brightness=100)])
    await asyncio.sleep(0.01)

    # second submit on a different key while the first is in-flight; must NOT be dropped
    await coalescer.submit("light:b", [Command(room=49, channel=6, brightness=200)])

    sender.release()
    await asyncio.sleep(0.05)

    # both calls land; ordering not asserted because batch iteration is dict order
    levels = sorted(call[0].brightness for call in sender.calls)
    assert levels == [100, 200]

    coalescer.stop()
    await worker


@pytest.mark.asyncio
async def test_stop_drains_and_returns():
    sender = _RecordingSender()
    coalescer = Coalescer(sender)
    worker = asyncio.create_task(coalescer.run())

    await coalescer.submit("light:a", [Command(room=41, channel=3, brightness=100)])
    await asyncio.sleep(0.02)
    coalescer.stop()
    await asyncio.wait_for(worker, timeout=0.5)


@pytest.mark.asyncio
async def test_submit_with_empty_commands_is_noop():
    sender = _RecordingSender()
    coalescer = Coalescer(sender)
    worker = asyncio.create_task(coalescer.run())

    await coalescer.submit("light:a", [])
    await asyncio.sleep(0.02)
    assert sender.calls == []

    coalescer.stop()
    await worker
