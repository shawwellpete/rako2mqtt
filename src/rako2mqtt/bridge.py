"""Async UDP listener (status frames) and async commander (outbound, UDP or HTTP)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aiohttp

from .ack import AckTracker
from .config import BridgeConfig
from .protocol import Command, DecodeError, StatusFrame

log = logging.getLogger(__name__)


class _StatusProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_frame: Callable[[StatusFrame], Awaitable[None]]) -> None:
        self._on_frame = on_frame

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # noqa: ARG002
        try:
            frame = StatusFrame.decode(data)
        except DecodeError as exc:
            log.debug("dropping undecodable UDP frame: %s (raw=%r)", exc, data)
            return
        except Exception as exc:  # noqa: BLE001 - never let one bad LAN frame kill the listener
            log.warning("unexpected error decoding UDP frame: %s (raw=%r)", exc, data)
            return
        log.debug(
            "rx room=%d ch=%d cmd=%s bri=%d scene=%s",
            frame.room,
            frame.channel,
            frame.command.name,
            frame.brightness,
            frame.scene,
        )
        asyncio.create_task(self._on_frame(frame))

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP socket error: %s", exc)


async def listen_status(
    config: BridgeConfig,
    on_frame: Callable[[StatusFrame], Awaitable[None]],
) -> asyncio.DatagramTransport:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _StatusProtocol(on_frame),
        local_addr=("0.0.0.0", config.udp_port),
        reuse_port=True,
    )
    log.info("listening for Rako status frames on udp/%d", config.udp_port)
    return transport


class Commander(Protocol):
    """Shared async surface for both HTTP and UDP commanders."""

    async def __aenter__(self) -> Commander: ...
    async def __aexit__(self, *exc_info: object) -> None: ...
    async def send(self, cmd: Command) -> None: ...
    async def send_many(self, commands: list[Command]) -> None: ...


class HttpCommander:
    """HTTP GET /rako.cgi commander.

    Kept as a fallback for environments where the bridge UDP command port is
    firewalled or behaving badly. The bridge HTTP server serialises requests
    at ~700ms each, so RGBW writes here take ~3s wall clock even with
    asyncio.gather() fan-out.
    """

    def __init__(self, config: BridgeConfig, dry_run: bool = False) -> None:
        self._url = f"http://{config.host}/rako.cgi"
        self._timeout = aiohttp.ClientTimeout(total=config.http_timeout_sec)
        self._session: aiohttp.ClientSession | None = None
        self._dry_run = dry_run

    async def __aenter__(self) -> HttpCommander:
        self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def send(self, cmd: Command) -> None:
        params = cmd.http_params()
        if self._dry_run:
            log.info("[dry-run] would GET %s params=%s", self._url, params)
            return
        assert self._session is not None, "HttpCommander must be used as async context manager"
        try:
            async with self._session.get(self._url, params=params) as resp:
                body = await resp.text()
                log.debug("tx-http %s -> %s (%s)", params, resp.status, body.strip())
        except (TimeoutError, aiohttp.ClientError) as exc:
            log.warning("bridge HTTP command failed: %s params=%s", exc, params)

    async def send_many(self, commands: list[Command]) -> None:
        if not commands:
            return
        # Serialise: the bridge HTTP server drops parallel GETs under load
        # (verified 2026-05-19 with asyncio.gather firing 4-5 channels at once).
        # Sequential matches the legacy containerised rakomqtt behaviour and
        # gives the ~700ms-per-command backpressure the bridge expects.
        # await asyncio.gather(*(self.send(c) for c in commands))
        for cmd in commands:
            await self.send(cmd)


class UdpCommander:
    """UDP datagram commander with ack-based retransmit.

    Per-command latency drops from ~700ms (HTTP) to sub-millisecond. This is the
    default; the bridge accepts the same wire format documented in
    docs/wire_format.md section 3.

    UDP is fire-and-forget at the wire level, so the commander pairs each send
    with a wait on the AckTracker. The bridge replies to each SET_LEVEL with a
    status frame on the same UDP port; that frame resolves the waiter. If no
    frame arrives within `ack_timeout_ms`, the command is retransmitted up to
    `max_retries` times. SET_LEVEL is idempotent, so duplicates are harmless.

    `udp_inter_command_ms` adds a sleep between sends in a `send_many` batch.
    Default 0 (fire all immediately, rely on ack-pacing). Bump it (e.g. 5-10)
    if you suspect bridge-side burst loss even with acks.

    Pass `ack_tracker=None` to fall back to the old fire-and-forget behaviour.
    """

    def __init__(
        self,
        config: BridgeConfig,
        dry_run: bool = False,
        ack_tracker: AckTracker | None = None,
    ) -> None:
        self._host = config.host
        self._port = config.udp_port
        self._inter_command_sec = max(0, config.udp_inter_command_ms) / 1000.0
        self._ack_timeout_sec = max(0, config.ack_timeout_ms) / 1000.0
        self._max_retries = max(0, config.max_retries)
        self._dry_run = dry_run
        self._ack_tracker = ack_tracker
        self._transport: asyncio.DatagramTransport | None = None

    async def __aenter__(self) -> UdpCommander:
        if self._dry_run:
            log.info("[dry-run] UdpCommander not opening socket")
            return self
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol,
            remote_addr=(self._host, self._port),
        )
        self._transport = transport
        log.info("udp commander connected to %s:%d", self._host, self._port)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    async def send(self, cmd: Command) -> None:
        """Send one command without waiting for ack. Used internally by
        `_send_with_ack` and for the dry-run / no-ack path.
        """
        data = cmd.to_udp_bytes()
        if self._dry_run:
            log.info(
                "[dry-run] would UDP send room=%d ch=%d %s bytes=%s",
                cmd.room,
                cmd.channel,
                "scene" if cmd.scene is not None else f"lev={cmd.brightness}",
                data.hex(),
            )
            return
        assert self._transport is not None, "UdpCommander must be used as async context manager"
        try:
            self._transport.sendto(data)
            log.debug(
                "tx-udp room=%d ch=%d %s bytes=%s",
                cmd.room,
                cmd.channel,
                "scene" if cmd.scene is not None else f"lev={cmd.brightness}",
                data.hex(),
            )
        except OSError as exc:
            log.warning("UDP send failed: %s cmd=%s", exc, cmd)

    async def _send_with_ack(self, cmd: Command) -> bool:
        """Send `cmd` and wait for a matching status frame; retransmit on timeout.

        Returns True if the bridge acked within the retry budget, False if all
        attempts timed out. SET_LEVEL is idempotent, so a False return means the
        command may or may not have been applied; caller's next round of cache
        diff will re-attempt if needed.
        """
        assert self._ack_tracker is not None
        # Scene commands are room-level (channel 0) and many bridges do not echo
        # them back as decodable SET_LEVEL frames. Skip ack-wait for those.
        if cmd.scene is not None:
            await self.send(cmd)
            return True
        attempts = self._max_retries + 1
        for attempt in range(1, attempts + 1):
            event = self._ack_tracker.expect(cmd.room, cmd.channel)
            await self.send(cmd)
            if self._ack_timeout_sec <= 0:
                return True  # ack disabled
            try:
                await asyncio.wait_for(event.wait(), timeout=self._ack_timeout_sec)
                if attempt > 1:
                    log.info(
                        "ack ok after retry room=%d ch=%d lev=%s attempt=%d/%d",
                        cmd.room,
                        cmd.channel,
                        cmd.brightness,
                        attempt,
                        attempts,
                    )
                return True
            except TimeoutError:
                log.warning(
                    "no ack room=%d ch=%d lev=%s attempt=%d/%d",
                    cmd.room,
                    cmd.channel,
                    cmd.brightness,
                    attempt,
                    attempts,
                )
        # All attempts timed out — drop the lingering waiter so a stale ack
        # arriving later does not resolve a future expect().
        self._ack_tracker.clear(cmd.room, cmd.channel)
        log.error(
            "command dropped after %d attempts room=%d ch=%d lev=%s",
            attempts,
            cmd.room,
            cmd.channel,
            cmd.brightness,
        )
        return False

    async def send_many(self, commands: list[Command]) -> None:
        if not commands:
            return
        send_one = self._send_with_ack if self._ack_tracker is not None else self.send
        for i, cmd in enumerate(commands):
            await send_one(cmd)
            if self._inter_command_sec and i < len(commands) - 1:
                await asyncio.sleep(self._inter_command_sec)


def make_commander(
    config: BridgeConfig,
    dry_run: bool = False,
    ack_tracker: AckTracker | None = None,
) -> Commander:
    transport = (config.transport or "udp").lower()
    if transport == "http":
        log.info("using HttpCommander (transport=http)")
        return HttpCommander(config, dry_run=dry_run)
    if transport == "udp":
        log.info(
            "using UdpCommander (transport=udp, ack=%s)",
            "on" if ack_tracker is not None and config.ack_timeout_ms > 0 else "off",
        )
        return UdpCommander(config, dry_run=dry_run, ack_tracker=ack_tracker)
    raise ValueError(f"bridge.transport must be 'udp' or 'http', got {transport!r}")
