"""Async UDP listener (status frames) and async commander (outbound, UDP or HTTP)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aiohttp

from .ack import AckTracker
from .config import BridgeConfig
from .events import FrameLog
from .protocol import Command, DecodeError, StatusFrame, describe_raw

log = logging.getLogger(__name__)

# Callback a commander fires when a command produced no bridge echo after the
# full retry budget — the "silently dropped" diagnostic (0.4.4).
OnDropped = Callable[[Command, int], Awaitable[None]]


class _StatusProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        on_frame: Callable[[StatusFrame], Awaitable[None]],
        frame_log: FrameLog | None = None,
    ) -> None:
        self._on_frame = on_frame
        self._frame_log = frame_log
        # Keep strong references to in-flight handler tasks: asyncio only holds
        # a weak ref to tasks, so a fire-and-forget task can be GC'd mid-flight.
        self._tasks: set[asyncio.Task] = set()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # noqa: ARG002
        try:
            frame = StatusFrame.decode(data)
        except DecodeError as exc:
            # Not an error: FADE_UP/FADE_DOWN/STOP wall-plate presses land here
            # by design (no level payload). Log them to the frame log so a
            # physical dim-button hold is visible in forensics.
            log.debug("undecodable UDP frame: %s (raw=%r)", exc, data)
            if self._frame_log is not None:
                self._frame_log.log("rx_undecodable", reason=str(exc), **describe_raw(data))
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
        if self._frame_log is not None:
            self._frame_log.log(
                "rx",
                room=frame.room,
                ch=frame.channel,
                cmd=frame.command.name,
                level=frame.brightness,
                scene=frame.scene,
            )
        task = asyncio.create_task(self._on_frame(frame))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP socket error: %s", exc)


async def listen_status(
    config: BridgeConfig,
    on_frame: Callable[[StatusFrame], Awaitable[None]],
    frame_log: FrameLog | None = None,
) -> asyncio.DatagramTransport:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _StatusProtocol(on_frame, frame_log),
        local_addr=("0.0.0.0", config.udp_port),
        reuse_port=True,
    )
    log.info("listening for Rako status frames on udp/%d", config.udp_port)
    return transport


class Commander(Protocol):
    """Shared async surface for both HTTP and UDP commanders."""

    on_dropped: OnDropped | None

    async def __aenter__(self) -> Commander: ...
    async def __aexit__(self, *exc_info: object) -> None: ...
    async def send(self, cmd: Command) -> None: ...
    async def send_many(self, commands: list[Command]) -> None: ...


class _AckRetryMixin:
    """Ack-correlated send-with-retry, shared by both transports (0.4.4).

    The bridge broadcasts a SET_LEVEL status frame on UDP/9761 for every
    level-CHANGING command it processes, regardless of whether the command
    arrived by UDP or HTTP. Treating that echo as an ack means a silently
    dropped command (the bridge's known behaviour under load) becomes a
    retransmit and, after the retry budget, an explicit `dropped` event
    instead of an invisible failure.

    Commands with `expect_ack=False` (cache says no level change, so no echo
    is expected) and scene commands (no per-channel echo by design) are sent
    fire-and-forget.

    Host classes provide: send(), _ack_tracker, _ack_timeout_sec, _max_retries,
    _inter_command_sec, _dry_run, _frame_log, on_dropped, _transport_name.
    """

    _ack_tracker: AckTracker | None
    _ack_timeout_sec: float
    _max_retries: int
    _inter_command_sec: float
    _dry_run: bool
    _frame_log: FrameLog | None
    on_dropped: OnDropped | None
    _transport_name: str

    async def send(self, cmd: Command) -> None:  # pragma: no cover - host class implements
        raise NotImplementedError

    async def _send_with_ack(self, cmd: Command) -> bool:
        """Send `cmd` and wait for a matching status frame; retransmit on timeout.

        Returns True if the bridge acked (or no ack was expected), False if all
        attempts timed out. SET_LEVEL is idempotent, so retransmits are harmless.
        """
        assert self._ack_tracker is not None
        # Scene commands are room-level (channel 0) and many bridges do not echo
        # them back as decodable SET_LEVEL frames. Skip ack-wait for those, for
        # no-op commands (no level change means no echo, by bridge design), and
        # in dry-run (nothing real was sent, nothing will echo).
        if cmd.scene is not None or not cmd.expect_ack or self._dry_run:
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
        if self._frame_log is not None:
            self._frame_log.log(
                "dropped",
                transport=self._transport_name,
                room=cmd.room,
                ch=cmd.channel,
                level=cmd.brightness,
                attempts=attempts,
            )
        if self.on_dropped is not None:
            try:
                await self.on_dropped(cmd, attempts)
            except Exception:  # noqa: BLE001 - reporting must not break sending
                log.exception("on_dropped callback failed")
        return False

    async def send_many(self, commands: list[Command]) -> None:
        if not commands:
            return
        send_one = self._send_with_ack if self._ack_tracker is not None else self.send
        for i, cmd in enumerate(commands):
            await send_one(cmd)
            if self._inter_command_sec and i < len(commands) - 1:
                await asyncio.sleep(self._inter_command_sec)

    def _log_tx(self, cmd: Command) -> None:
        if self._frame_log is not None:
            self._frame_log.log(
                "tx",
                transport=self._transport_name,
                room=cmd.room,
                ch=cmd.channel,
                level=cmd.brightness if cmd.scene is None else None,
                scene=cmd.scene,
                expect_ack=cmd.expect_ack if cmd.scene is None else None,
            )


class HttpCommander(_AckRetryMixin):
    """HTTP GET /rako.cgi commander.

    The production transport at Shaw Well: the bridge's HTTP server serialises
    requests (~700ms each), which doubles as pacing the bridge can keep up
    with. Since 0.4.4 it shares the ack-correlated retry logic with the UDP
    commander — the bridge's SET_LEVEL echo arrives on UDP/9761 regardless of
    the command transport.
    """

    _transport_name = "http"

    def __init__(
        self,
        config: BridgeConfig,
        dry_run: bool = False,
        ack_tracker: AckTracker | None = None,
        frame_log: FrameLog | None = None,
    ) -> None:
        self._url = f"http://{config.host}/rako.cgi"
        self._timeout = aiohttp.ClientTimeout(total=config.http_timeout_sec)
        self._session: aiohttp.ClientSession | None = None
        self._dry_run = dry_run
        self._ack_tracker = ack_tracker
        self._ack_timeout_sec = max(0, config.ack_timeout_ms) / 1000.0
        self._max_retries = max(0, config.max_retries)
        self._inter_command_sec = 0.0  # the bridge HTTP server already serialises
        self._frame_log = frame_log
        self.on_dropped: OnDropped | None = None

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
        self._log_tx(cmd)
        try:
            async with self._session.get(self._url, params=params) as resp:
                body = await resp.text()
                if resp.status != 200:
                    log.warning(
                        "bridge HTTP command got status %d params=%s body=%r",
                        resp.status,
                        params,
                        body.strip()[:120],
                    )
                else:
                    log.debug("tx-http %s -> %s (%s)", params, resp.status, body.strip())
        except (TimeoutError, aiohttp.ClientError) as exc:
            log.warning("bridge HTTP command failed: %s params=%s", exc, params)


class UdpCommander(_AckRetryMixin):
    """UDP datagram commander with ack-based retransmit.

    Per-command latency drops from ~700ms (HTTP) to sub-millisecond. The bridge
    accepts the same wire format documented in docs/wire_format.md section 3.

    `udp_inter_command_ms` adds a sleep between sends in a `send_many` batch.
    Default 0 (fire all immediately, rely on ack-pacing). Bump it (e.g. 5-10)
    if you suspect bridge-side burst loss even with acks.

    Pass `ack_tracker=None` to fall back to fire-and-forget behaviour.
    """

    _transport_name = "udp"

    def __init__(
        self,
        config: BridgeConfig,
        dry_run: bool = False,
        ack_tracker: AckTracker | None = None,
        frame_log: FrameLog | None = None,
    ) -> None:
        self._host = config.host
        self._port = config.udp_port
        self._inter_command_sec = max(0, config.udp_inter_command_ms) / 1000.0
        self._ack_timeout_sec = max(0, config.ack_timeout_ms) / 1000.0
        self._max_retries = max(0, config.max_retries)
        self._dry_run = dry_run
        self._ack_tracker = ack_tracker
        self._frame_log = frame_log
        self.on_dropped: OnDropped | None = None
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
        self._log_tx(cmd)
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


def make_commander(
    config: BridgeConfig,
    dry_run: bool = False,
    ack_tracker: AckTracker | None = None,
    frame_log: FrameLog | None = None,
) -> Commander:
    transport = (config.transport or "udp").lower()
    ack_state = "on" if ack_tracker is not None and config.ack_timeout_ms > 0 else "off"
    if transport == "http":
        log.info("using HttpCommander (transport=http, ack=%s)", ack_state)
        return HttpCommander(config, dry_run=dry_run, ack_tracker=ack_tracker, frame_log=frame_log)
    if transport == "udp":
        log.info("using UdpCommander (transport=udp, ack=%s)", ack_state)
        return UdpCommander(config, dry_run=dry_run, ack_tracker=ack_tracker, frame_log=frame_log)
    raise ValueError(f"bridge.transport must be 'udp' or 'http', got {transport!r}")
