"""Per-channel ack tracker for send-with-retry (both transports since 0.4.4).

The bridge broadcasts a SET_LEVEL status frame on UDP/9761 when it processes a
level-changing command, whether that command arrived by UDP or HTTP. Treating
that status frame as an ACK lets the commander retransmit a command the bridge
silently dropped instead of losing it.

Match by (room, channel). We do NOT match on brightness: the bridge may report a
slightly different applied level (rounding, scene curve), and a wall-plate
button press for the same channel mid-flight is still a valid signal that the
bridge is processing traffic for that target. False-positive ACKs are
self-correcting (next coalesced send re-asserts the desired level).
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)


class AckTracker:
    def __init__(self) -> None:
        self._waiters: dict[tuple[int, int], asyncio.Event] = {}

    def expect(self, room: int, channel: int) -> asyncio.Event:
        """Register a waiter for the next status frame on (room, channel).

        Replaces any prior waiter for the same key (the older send was
        superseded or never going to be acked, drop it).
        """
        key = (room, channel)
        event = asyncio.Event()
        self._waiters[key] = event
        return event

    def notify(self, room: int, channel: int) -> None:
        """Resolve a pending waiter, if any, on (room, channel)."""
        key = (room, channel)
        event = self._waiters.pop(key, None)
        if event is not None:
            event.set()

    def clear(self, room: int, channel: int) -> None:
        """Drop a pending waiter without resolving it (final-failure cleanup)."""
        self._waiters.pop((room, channel), None)
