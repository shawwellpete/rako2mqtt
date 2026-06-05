"""End-to-end tests for UdpCommander's ack-based retransmit path.

Substitutes a fake transport so we can observe what was actually sent and how
the commander reacts when acks do or do not arrive.
"""

import asyncio

from rako2mqtt.ack import AckTracker
from rako2mqtt.bridge import UdpCommander
from rako2mqtt.config import BridgeConfig
from rako2mqtt.protocol import Command


class _FakeTransport:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendto(self, data: bytes) -> None:  # noqa: ARG002 (mirrors asyncio API)
        self.sent.append(bytes(data))


def _commander(
    ack_tracker: AckTracker,
    *,
    ack_timeout_ms: int = 50,
    max_retries: int = 2,
    inter_ms: int = 0,
) -> tuple[UdpCommander, _FakeTransport]:
    cfg = BridgeConfig(
        host="127.0.0.1",
        udp_port=9761,
        transport="udp",
        udp_inter_command_ms=inter_ms,
        ack_timeout_ms=ack_timeout_ms,
        max_retries=max_retries,
    )
    cmdr = UdpCommander(cfg, dry_run=False, ack_tracker=ack_tracker)
    transport = _FakeTransport()
    cmdr._transport = transport  # noqa: SLF001 — test fixture
    return cmdr, transport


async def test_send_with_ack_returns_after_first_ack():
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=200)
    cmd = Command(room=45, channel=7, brightness=15)

    async def deliver_ack():
        await asyncio.sleep(0.01)
        tracker.notify(45, 7)

    asyncio.create_task(deliver_ack())
    ok = await cmdr._send_with_ack(cmd)  # noqa: SLF001
    assert ok is True
    assert len(transport.sent) == 1


async def test_send_with_ack_retransmits_until_ack():
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=30, max_retries=2)
    cmd = Command(room=45, channel=7, brightness=15)

    async def ack_on_third_send():
        # Wait long enough for the first two sends to time out, then ack.
        await asyncio.sleep(0.075)
        tracker.notify(45, 7)

    asyncio.create_task(ack_on_third_send())
    ok = await cmdr._send_with_ack(cmd)  # noqa: SLF001
    assert ok is True
    # Three sends: initial + 2 retransmits, then ack on the third wait.
    assert len(transport.sent) == 3


async def test_send_with_ack_drops_after_exhausting_retries():
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=10, max_retries=2)
    cmd = Command(room=45, channel=7, brightness=15)

    ok = await cmdr._send_with_ack(cmd)  # noqa: SLF001
    assert ok is False
    # initial + 2 retries = 3 sends, then give up.
    assert len(transport.sent) == 3
    # Waiter should be cleared so a stale late ack does not resolve future
    # expects on the same key.
    event = tracker.expect(45, 7)
    assert not event.is_set()


async def test_send_many_acks_each_command_independently():
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=100, max_retries=0)
    cmds = [
        Command(room=45, channel=7, brightness=10),
        Command(room=45, channel=8, brightness=20),
        Command(room=45, channel=9, brightness=30),
        Command(room=45, channel=10, brightness=40),
    ]

    async def deliver_acks():
        # Simulate the bridge echoing each command shortly after it lands.
        for cmd in cmds:
            await asyncio.sleep(0.005)
            tracker.notify(cmd.room, cmd.channel)

    asyncio.create_task(deliver_acks())
    await cmdr.send_many(cmds)
    assert len(transport.sent) == 4


async def test_scene_command_is_sent_without_ack_wait():
    # Scene (channel 0) commands don't get a SET_LEVEL echo from the bridge,
    # so they bypass the ack-wait to avoid spending the full timeout budget
    # on every scene call.
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=999_000, max_retries=2)
    scene_cmd = Command(room=45, channel=0, scene=1)
    ok = await asyncio.wait_for(cmdr._send_with_ack(scene_cmd), timeout=0.2)  # noqa: SLF001
    assert ok is True
    assert len(transport.sent) == 1


async def test_disabled_ack_falls_through_immediately():
    # ack_timeout_ms=0 disables ack-wait entirely.
    tracker = AckTracker()
    cmdr, transport = _commander(tracker, ack_timeout_ms=0, max_retries=2)
    cmd = Command(room=45, channel=7, brightness=15)
    ok = await asyncio.wait_for(cmdr._send_with_ack(cmd), timeout=0.1)  # noqa: SLF001
    assert ok is True
    assert len(transport.sent) == 1
