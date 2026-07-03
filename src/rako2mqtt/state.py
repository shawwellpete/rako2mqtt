"""Per-channel state cache and RGBW composite recomposition."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .config import RgbwLight, Settings

log = logging.getLogger(__name__)


@dataclass
class CompositeState:
    state: str  # "ON" or "OFF"
    brightness: int
    rgbw: tuple[int, int, int, int]


class ChannelCache:
    """Holds last-known brightness per (room, channel).

    Used to recompose RGBW composite state from per-channel SET_LEVEL broadcasts.
    """

    def __init__(self) -> None:
        self._levels: dict[tuple[int, int], int] = {}

    def update(self, room: int, channel: int, brightness: int) -> None:
        self._levels[(room, channel)] = max(0, min(255, int(brightness)))

    def get(self, room: int, channel: int) -> int:
        return self._levels.get((room, channel), 0)

    def invalidate_room(self, room: int) -> None:
        """Drop all per-channel cache entries for `room`.

        Called after a room-level (channel 0) scene command: the Rako bridge
        does not echo SET_LEVEL frames for individual channels after a scene
        fire, so the per-channel cache becomes stale relative to physical state.
        After 0.3.6 dropped the per-channel diff-skip the suppression concern
        is gone, but the cache is still read by `_commands_for_light` to
        reconstruct the colour ratio for brightness-only RGBW changes; a stale
        cache there would produce the wrong colour after a scene. Dropping the
        entries forces the next brightness-only command to fall through to the
        cur_peak==0 white-default branch instead of using stale ratios.
        """
        self._levels = {key: lev for key, lev in self._levels.items() if key[0] != room}

    def composite_for(self, light: RgbwLight) -> CompositeState:
        r = self.get(light.room, light.r)
        g = self.get(light.room, light.g)
        b = self.get(light.room, light.b)
        w = self.get(light.room, light.w)
        bri = max(r, g, b, w)
        state = "ON" if bri > 0 else "OFF"
        return CompositeState(state=state, brightness=bri, rgbw=(r, g, b, w))


class SceneEchoGuard:
    """Suppress the bridge's SET_SCENE echo of a scene WE just fired (0.4.4).

    An HA-originated room scene publishes its scene event + predicted state
    immediately; the bridge then broadcasts the same SET_SCENE back 0-2s later
    (verified in production logs 2026-07-03), which used to publish everything
    a second time — double-firing any HA automation on rako/room/N/scene.

    record() when we fire a scene ourselves; suppress() consumes the matching
    entry once, so a genuine wall-plate press of the same scene later still
    gets through. Entries older than `window_sec` are ignored and pruned.
    """

    def __init__(self, window_sec: float = 3.0, clock: Callable[[], float] = time.monotonic):
        self._window = window_sec
        self._clock = clock
        self._fired: dict[tuple[int, int], float] = {}

    def record(self, room: int, scene: int) -> None:
        now = self._clock()
        # Lazy prune so abandoned entries (bridge never echoed) don't accumulate.
        self._fired = {k: t for k, t in self._fired.items() if now - t <= self._window}
        self._fired[(room, scene)] = now

    def suppress(self, room: int, scene: int) -> bool:
        ts = self._fired.pop((room, scene), None)
        return ts is not None and (self._clock() - ts) <= self._window


class CompositeDebouncer:
    """Coalesces rapid per-channel broadcasts into one composite publish per fixture.

    The four UDP broadcasts after an HA RGBW command typically arrive within a few ms;
    debounce_ms keeps them as a single publish back to HA instead of 4 partial states.
    """

    def __init__(
        self,
        settings: Settings,
        cache: ChannelCache,
        publish_cb: Callable[[RgbwLight, CompositeState], Awaitable[None]],
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._publish = publish_cb
        self._pending: dict[str, asyncio.TimerHandle] = {}
        self._lock = asyncio.Lock()
        # Strong refs to in-flight publish tasks (asyncio holds only weak refs).
        self._tasks: set[asyncio.Task] = set()

    async def maybe_schedule(self, room: int, channel: int) -> None:
        light = self._settings.light_for(room, channel)
        if light is None:
            return
        async with self._lock:
            existing = self._pending.pop(light.id, None)
            if existing is not None:
                existing.cancel()
            loop = asyncio.get_running_loop()
            delay = self._settings.rgbw_debounce_ms / 1000.0
            handle = loop.call_later(delay, lambda: self._fire(light))
            self._pending[light.id] = handle

    def _fire(self, light: RgbwLight) -> None:
        self._pending.pop(light.id, None)
        state = self._cache.composite_for(light)
        log.debug(
            "rgbw composite publish: %s room=%d rgbw=%s bri=%d state=%s",
            light.id,
            light.room,
            state.rgbw,
            state.brightness,
            state.state,
        )
        # publish is a coroutine; schedule it on the loop and don't await here
        task = asyncio.create_task(self._publish(light, state))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def cancel_pending(self) -> None:
        """Cancel un-fired timers. Called on MQTT session teardown so a stale
        timer doesn't publish on a closed client after reconnect."""
        for handle in self._pending.values():
            handle.cancel()
        self._pending.clear()


def split_rgbw_command(
    rgbw: tuple[int, int, int, int], brightness: int
) -> tuple[int, int, int, int]:
    """Apply HA's rgbw brightness scaling: preserve colour ratios, max channel = brightness.

    Mirrors scripts.yaml `*_rgbw_state_forwarding`:
        scale = bri / max(r,g,b,w)  if max > 0 else 0
        out_c = round(c * scale)

    HA's color_mode=rgbw treats the rgbw tuple as the "shape" and brightness as the
    overall scale. This is the inverse of how some libraries handle it; preserve
    the existing behaviour so HA scenes don't change colour after the rewrite.
    """
    r, g, b, w = rgbw
    peak = max(r, g, b, w)
    if peak <= 0:
        return (0, 0, 0, 0)
    scale = brightness / peak
    return (
        max(0, min(255, round(r * scale))),
        max(0, min(255, round(g * scale))),
        max(0, min(255, round(b * scale))),
        max(0, min(255, round(w * scale))),
    )
