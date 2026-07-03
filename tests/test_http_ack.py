"""0.4.4: HttpCommander shares the ack-correlated retry path with UDP.

The bridge's SET_LEVEL echo arrives on UDP/9761 regardless of the command
transport, so HTTP sends are verified (and retried / reported dropped) too.
These tests stub `send` so no real HTTP happens.
"""

import asyncio

from rako2mqtt.ack import AckTracker
from rako2mqtt.bridge import HttpCommander
from rako2mqtt.config import BridgeConfig
from rako2mqtt.protocol import Command


def _commander(
    ack_tracker: AckTracker | None,
    *,
    ack_timeout_ms: int = 30,
    max_retries: int = 2,
) -> tuple[HttpCommander, list[Command]]:
    cfg = BridgeConfig(
        host="127.0.0.1",
        transport="http",
        ack_timeout_ms=ack_timeout_ms,
        max_retries=max_retries,
    )
    cmdr = HttpCommander(cfg, dry_run=False, ack_tracker=ack_tracker)
    sent: list[Command] = []

    async def fake_send(cmd: Command) -> None:
        sent.append(cmd)

    cmdr.send = fake_send  # type: ignore[method-assign]
    return cmdr, sent


async def test_http_send_many_waits_for_ack():
    tracker = AckTracker()
    cmdr, sent = _commander(tracker, ack_timeout_ms=200)
    cmd = Command(room=41, channel=14, brightness=255)

    async def deliver_ack():
        await asyncio.sleep(0.01)
        tracker.notify(41, 14)

    asyncio.create_task(deliver_ack())
    await cmdr.send_many([cmd])
    assert sent == [cmd]


async def test_http_retransmits_then_reports_drop():
    tracker = AckTracker()
    cmdr, sent = _commander(tracker, ack_timeout_ms=10, max_retries=2)
    dropped: list[tuple[Command, int]] = []

    async def on_dropped(cmd: Command, attempts: int) -> None:
        dropped.append((cmd, attempts))

    cmdr.on_dropped = on_dropped
    cmd = Command(room=41, channel=14, brightness=0)
    await cmdr.send_many([cmd])
    # initial + 2 retries, then the drop callback fires exactly once.
    assert len(sent) == 3
    assert dropped == [(cmd, 3)]


async def test_http_no_op_command_skips_ack_wait():
    # expect_ack=False (cache says no level change): sent once, fire-and-forget,
    # no drop report even though no echo will ever arrive.
    tracker = AckTracker()
    cmdr, sent = _commander(tracker, ack_timeout_ms=999_000, max_retries=2)
    dropped: list[tuple[Command, int]] = []

    async def on_dropped(cmd: Command, attempts: int) -> None:
        dropped.append((cmd, attempts))

    cmdr.on_dropped = on_dropped
    cmd = Command(room=41, channel=14, brightness=255, expect_ack=False)
    await asyncio.wait_for(cmdr.send_many([cmd]), timeout=0.2)
    assert len(sent) == 1
    assert dropped == []


async def test_http_scene_command_skips_ack_wait():
    tracker = AckTracker()
    cmdr, sent = _commander(tracker, ack_timeout_ms=999_000, max_retries=2)
    scene_cmd = Command(room=45, channel=0, scene=1)
    await asyncio.wait_for(cmdr.send_many([scene_cmd]), timeout=0.2)
    assert len(sent) == 1


async def test_http_without_tracker_is_fire_and_forget():
    cmdr, sent = _commander(None)
    cmd = Command(room=41, channel=14, brightness=128)
    await asyncio.wait_for(cmdr.send_many([cmd]), timeout=0.2)
    assert len(sent) == 1
