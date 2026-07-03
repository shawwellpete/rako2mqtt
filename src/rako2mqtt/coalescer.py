"""Latest-wins inbound coalescer.

Between MQTT-set receipt and bridge send, replace any not-yet-sent command for
the same target key with the newer one. Stops colour-wheel drags from queuing
a long tail of stale intermediate positions while the worker drains.

Independent keys (different lights, different channels) supersede independently:
a burst of updates to one fixture never *queues behind* stale updates to
another. Actual sends are still serialised by the single worker — the bridge
processes one command at a time anyway — so a large batch on one key does delay
the first send for the next key by that batch's wall-clock.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from .protocol import Command

log = logging.getLogger(__name__)


class _Sender(Protocol):
    async def send_many(self, commands: list[Command]) -> None: ...


class Coalescer:
    def __init__(self, sender: _Sender) -> None:
        self._sender = sender
        self._pending: dict[str, list[Command]] = {}
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._stopped = False

    async def submit(self, key: str, commands: list[Command]) -> None:
        if not commands:
            return
        async with self._lock:
            superseded = self._pending.get(key) is not None
            self._pending[key] = list(commands)
        if superseded:
            log.debug("coalesced superseded pending command for key=%s", key)
        self._wake.set()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    async def run(self) -> None:
        while not self._stopped:
            await self._wake.wait()
            async with self._lock:
                batch = self._pending
                self._pending = {}
                self._wake.clear()
            if self._stopped:
                return
            for key, commands in batch.items():
                try:
                    await self._sender.send_many(commands)
                except Exception:
                    log.exception("coalescer send failed for key=%s", key)
