"""Async event-loop entry point. Wires MQTT, bridge UDP listener and HTTP commander."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import aiomqtt

from . import __version__, config
from . import mqtt as mqtt_mod
from .ack import AckTracker
from .bridge import listen_status, make_commander
from .coalescer import Coalescer
from .config import RgbwLight, Settings
from .events import FrameLog
from .protocol import Command, CommandType, StatusFrame, brightness_to_scene
from .scenes import MAX_SCENE, SceneCatalog, fetch_scene_catalog
from .state import (
    ChannelCache,
    CompositeDebouncer,
    CompositeState,
    SceneEchoGuard,
    split_rgbw_command,
)

HEARTBEAT_PATH = Path(os.environ.get("RAKO2MQTT_HEARTBEAT", "/tmp/rako2mqtt-heartbeat"))
HEARTBEAT_INTERVAL_SEC = 10.0

log = logging.getLogger("rako2mqtt")


async def _publish_channel_state(
    client: aiomqtt.Client,
    settings: Settings,
    frame: StatusFrame,
) -> None:
    if frame.command == CommandType.SET_LEVEL:
        topic = mqtt_mod.channel_state_topic(settings.mqtt.base_topic, frame.room, frame.channel)
    else:
        topic = mqtt_mod.room_state_topic(settings.mqtt.base_topic, frame.room)
    payload = mqtt_mod.encode_channel_state(frame.brightness)
    await client.publish(topic, payload=payload, qos=1, retain=settings.mqtt.retain)


async def _publish_composite(
    client: aiomqtt.Client,
    settings: Settings,
    light: RgbwLight,
    state: CompositeState,
) -> None:
    topic = mqtt_mod.composite_state_topic(settings.mqtt.base_topic, light)
    payload = mqtt_mod.encode_composite_state(state.brightness, state.rgbw)
    await client.publish(topic, payload=payload, qos=1, retain=settings.mqtt.retain)


def _scene_from_room_payload(payload: dict) -> int:
    """Resolve the Rako scene number a room-level /set payload asks for.

    Way B (0.4.0): an explicit {"scene": N} wins. Otherwise fall back to the
    brightness->scene bucket mapping for backward compatibility.
    """
    if "scene" in payload:
        return max(0, min(MAX_SCENE, int(payload["scene"])))
    return brightness_to_scene(int(payload.get("brightness", 0)))


def _commands_for_room(target: mqtt_mod.RoomTarget, payload: dict) -> list[Command]:
    return [Command(room=target.room, channel=0, scene=_scene_from_room_payload(payload))]


async def _publish_scene_state(
    client: aiomqtt.Client,
    settings: Settings,
    cache: ChannelCache,
    catalog: SceneCatalog | None,
    room: int,
    scene: int,
) -> bool:
    """Publish predicted per-channel + composite state for a fired scene.

    Returns True if the scene was found in the catalog and state published. The
    bridge does not echo per-channel SET_LEVEL frames after a scene, so without
    this HA would show stale state. Looking the levels up from the bridge's own
    rako.xml also primes the cache with accurate post-scene values, so a later
    brightness-only nudge rescales from the right colour instead of from zero.
    """
    # Scene-event topic (0.4.3). Fire BEFORE the catalog lookup so it publishes
    # for every scene fire on every path — wall-plate (on_frame), HA room
    # command, and channel-0 OFF (scene 0) — including catalog-less / dummy
    # rooms. Non-retained: this is a button-press EVENT, not state, so it must
    # not replay on HA reconnect and re-drive lights. HA automations subscribe
    # to rako/room/<N>/scene to mirror non-Rako (Zigbee) fixtures to the look.
    await client.publish(
        mqtt_mod.room_scene_topic(settings.mqtt.base_topic, room),
        payload=mqtt_mod.encode_scene_event(scene),
        qos=1,
        retain=False,
    )
    if catalog is None:
        return False
    levels = catalog.levels_for(room, scene)
    if levels is None:
        return False
    for channel, level in levels.items():
        cache.update(room, channel, level)
        topic = mqtt_mod.channel_state_topic(settings.mqtt.base_topic, room, channel)
        await client.publish(
            topic, payload=mqtt_mod.encode_channel_state(level), qos=1, retain=settings.mqtt.retain
        )
    for light in settings.lights:
        if light.room != room:
            continue
        rgbw = (
            levels.get(light.r, 0),
            levels.get(light.g, 0),
            levels.get(light.b, 0),
            levels.get(light.w, 0),
        )
        await _publish_composite(
            client,
            settings,
            light,
            CompositeState(
                state="ON" if max(rgbw) > 0 else "OFF", brightness=max(rgbw), rgbw=rgbw
            ),
        )
    log.info("scene state synced room=%d scene=%d (%d channels)", room, scene, len(levels))
    return True


def _commands_for_channel(
    target: mqtt_mod.ChannelTarget, payload: dict, cache: ChannelCache | None = None
) -> list[Command]:
    # 0.3.6 (Option B): no diff-skip. Per-channel commands always fire — the
    # cache can be poisoned by HA optimistic state writes or failed scene fires,
    # so cache==brightness is not a reliable proxy for "already there".
    # 0.4.4: the cache returns, but ONLY to decide `expect_ack`. The bridge
    # echoes level-CHANGING commands only, so a command the cache says is a
    # no-op must not wait for an echo that will never come (false "dropped"
    # reports + a pointless retry stall). The command itself still always fires.
    brightness = int(payload.get("brightness", 0))
    expect_ack = cache is None or cache.get(target.room, target.channel) != brightness
    log.info("channel send room=%d ch=%d lev=%d", target.room, target.channel, brightness)
    return [
        Command(
            room=target.room, channel=target.channel, brightness=brightness, expect_ack=expect_ack
        )
    ]


def _commands_for_light(
    light: RgbwLight, payload: dict, cache: ChannelCache | None = None
) -> list[Command]:
    state = payload.get("state", "ON")
    if state == "OFF":
        targets = [(ch, 0) for ch in light.channels]
    else:
        color = payload.get("color") or {}
        color_provided = any(k in color for k in ("r", "g", "b", "w"))
        if color_provided:
            # HA's rgbw convention: output per channel = color * brightness / 255.
            # color is the shape, brightness is the scale; HA always sends both for
            # rgbw lights with `brightness: true`. Do NOT renormalise color to peak
            # 255 before scaling — that undoes the dim the user just dialled in.
            r = int(color.get("r", 0))
            g = int(color.get("g", 0))
            b = int(color.get("b", 0))
            w = int(color.get("w", 0))
            brightness = int(payload.get("brightness", 255))
            scaled = (
                max(0, min(255, round(r * brightness / 255))),
                max(0, min(255, round(g * brightness / 255))),
                max(0, min(255, round(b * brightness / 255))),
                max(0, min(255, round(w * brightness / 255))),
            )
        else:
            # Brightness-only change or bare {state: ON}: keep the current colour
            # ratio from the cache and rescale to the new brightness. HA sends a
            # brightness slider move WITHOUT a color key; without this branch the
            # split would see peak=0 and zero every channel.
            if cache is not None:
                cur = (
                    cache.get(light.room, light.r),
                    cache.get(light.room, light.g),
                    cache.get(light.room, light.b),
                    cache.get(light.room, light.w),
                )
            else:
                cur = (0, 0, 0, 0)
            cur_peak = max(cur)
            new_brightness = (
                int(payload["brightness"]) if "brightness" in payload else (cur_peak or 255)
            )
            if cur_peak == 0:
                # Light was off / never lit and no colour was given. Default to white
                # at the requested brightness rather than refuse to turn on.
                scaled = (0, 0, 0, new_brightness)
            else:
                scaled = split_rgbw_command(cur, new_brightness)
        targets = [
            (light.r, scaled[0]),
            (light.g, scaled[1]),
            (light.b, scaled[2]),
            (light.w, scaled[3]),
        ]
    # 0.3.6 (Option B): dropped per-channel diff-skip. All four channels of the
    # rgbw set are always emitted; the bridge ignores no-ops cheaply under the
    # HTTP transport. Sort so brighter channels go first: a RED -> GREEN
    # transition turns green on (yellow briefly) before turning red off, avoiding
    # a dark intermediate frame.
    # 0.4.4: the cache additionally decides `expect_ack` per channel — a no-op
    # command produces no bridge echo by design, so it must not be treated as
    # dropped when no ack arrives (see _commands_for_channel).
    targets.sort(key=lambda t: -t[1])
    return [
        Command(
            room=light.room,
            channel=ch,
            brightness=lev,
            expect_ack=cache is None or cache.get(light.room, ch) != lev,
        )
        for ch, lev in targets
    ]


async def _handle_inbound(
    settings: Settings,
    coalescer: Coalescer,
    cache: ChannelCache,
    message: aiomqtt.Message,
    client: aiomqtt.Client,
    catalog: SceneCatalog | None,
    scene_guard: SceneEchoGuard | None = None,
) -> None:
    # Retained-replay guard (0.4.3). HA's MQTT light integration publishes /set
    # commands with retain=True, so on every (re)subscribe the broker replays the
    # last command for EVERY topic. Those arrive with the retain flag set; a live
    # press arrives retain=False. Acting on the replay re-fires the whole house on
    # restart (the scene/blind "storm"). Ignore retained /set messages — only act
    # on live commands. (getattr keeps unit tests that build bare messages working.)
    if getattr(message, "retain", False):
        log.debug("ignoring retained /set replay on %s", message.topic)
        return
    target = mqtt_mod.parse_set_topic(settings.mqtt, str(message.topic))
    if target is None:
        log.debug("ignoring unrecognised set topic: %s", message.topic)
        return
    try:
        payload = mqtt_mod.decode_set_payload(message.payload if isinstance(message.payload, (bytes, bytearray)) else bytes(message.payload or b""))
    except ValueError as exc:
        log.warning("bad payload on %s: %s", message.topic, exc)
        return
    log.debug("inbound %s payload=%s", message.topic, payload)
    if isinstance(target, mqtt_mod.RoomTarget):
        scene = _scene_from_room_payload(payload)
        key = f"room:{target.room}"
        commands = [Command(room=target.room, channel=0, scene=scene)]
        # A room-level command fires a Rako scene whose per-channel results the
        # bridge does NOT echo. Publish the predicted state now from the catalog
        # (0.4.0); this also primes the cache with accurate post-scene levels. If
        # the scene is unknown, fall back to dropping the stale cache as before.
        # The bridge WILL echo the SET_SCENE command itself 0-2s later; record it
        # so on_frame suppresses the duplicate publish (0.4.4).
        if scene_guard is not None:
            scene_guard.record(target.room, scene)
        if not await _publish_scene_state(client, settings, cache, catalog, target.room, scene):
            cache.invalidate_room(target.room)
    elif isinstance(target, mqtt_mod.ChannelTarget):
        key = f"channel:{target.room}:{target.channel}"
        commands = _commands_for_channel(target, payload, cache)
        # Channel 0 is a Rako room-level "all" command, not a real channel: the
        # bridge physically moves every channel in the room but only echoes
        # channel 0, so the individual channel + composite RGBW entities go stale
        # (lights off, HA still shows ON). 0.4.2: when channel 0 turns the room
        # OFF, mirror it through the scene-0 state path (zero every known room
        # channel + republish per-channel and composite OFF). An "all ON" has no
        # single defined per-channel level, so for ON we drop the stale cache and
        # let subsequent frames repopulate, as before.
        if target.channel == 0:
            if int(payload.get("brightness", 0)) == 0:
                await _publish_scene_state(client, settings, cache, catalog, target.room, 0)
            else:
                cache.invalidate_room(target.room)
    else:
        light = next((light for light in settings.lights if light.id == target.light_id), None)
        if light is None:
            log.warning("set topic references unknown light id: %s", target.light_id)
            return
        key = f"light:{light.id}"
        commands = _commands_for_light(light, payload, cache)
    await coalescer.submit(key, commands)


async def _drain_retained_state(
    client: aiomqtt.Client,
    settings: Settings,
    cache: ChannelCache,
    silence_sec: float = 1.0,
) -> int:
    """Consume retained state-topic messages until the broker goes quiet.

    Returns the number of channels seeded. Called BEFORE /set subscriptions
    are added, so the only inbound traffic is the state-topic retained drain.
    Exits when `silence_sec` passes without a new message, or when 30s total
    elapse (safety floor in case the broker keeps trickling).
    """
    primed = 0
    deadline = asyncio.get_running_loop().time() + 30.0
    iterator = aiter(client.messages)
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            log.warning("retained drain hit 30s safety floor; proceeding")
            break
        try:
            message = await asyncio.wait_for(anext(iterator), timeout=min(silence_sec, remaining))
        except (TimeoutError, StopAsyncIteration):
            break
        topic = str(message.topic)
        target = mqtt_mod.parse_channel_state_topic(settings.mqtt, topic)
        if target is None:
            # Unexpected during the drain window (only state topic is subscribed);
            # log and ignore.
            log.debug("drain saw non-state topic, ignoring: %s", topic)
            continue
        payload = (
            message.payload
            if isinstance(message.payload, bytes | bytearray)
            else bytes(message.payload or b"")
        )
        brightness = mqtt_mod.decode_channel_state(payload)
        if brightness is None:
            continue
        cache.update(target.room, target.channel, brightness)
        primed += 1
    return primed


async def _maybe_prime_from_state_topic(
    settings: Settings, cache: ChannelCache, message: aiomqtt.Message
) -> bool:
    """If `message` is a per-channel state-topic publish, update the cache.

    Returns True if handled (caller should NOT route it to the /set inbound
    handler). Live publishes from our own state writes also flow through here,
    but cache.update is idempotent so the duplicate writes are harmless.

    The point of this path is to absorb the burst of retained state-topic
    messages the broker delivers on subscribe, so the cache starts populated
    instead of all-zero. The cache feeds the brightness-only colour-ratio
    reconstruction in `_commands_for_light` and, since 0.4.4, the expect_ack
    no-op gating (the bridge only echoes level-changing commands, so knowing
    the current level tells us whether to expect an echo).
    """
    topic = str(message.topic)
    target = mqtt_mod.parse_channel_state_topic(settings.mqtt, topic)
    if target is None:
        return False
    payload = (
        message.payload if isinstance(message.payload, bytes | bytearray) else bytes(message.payload or b"")
    )
    brightness = mqtt_mod.decode_channel_state(payload)
    if brightness is None:
        return True  # handled (state topic) even if undecodable
    cache.update(target.room, target.channel, brightness)
    log.debug("state-topic cache update room=%d ch=%d bri=%d", target.room, target.channel, brightness)
    return True


async def _run(settings: Settings) -> None:
    cache = ChannelCache()
    # Scene state sync (0.4.0): fetch the bridge's scene database once at boot.
    # Best-effort -- a missing/unreachable catalog degrades to room-level
    # brightness publishing, it never blocks startup.
    catalog: SceneCatalog | None = None
    if settings.bridge.scene_state_sync:
        url = settings.bridge.scene_catalog_url or f"http://{settings.bridge.host}/rako.xml"
        catalog = await fetch_scene_catalog(url, settings.bridge.scene_catalog_timeout_sec)
        if catalog is None or catalog.is_empty:
            log.warning(
                "scene state sync ON but catalog unavailable; scene fires will "
                "publish room-level brightness only"
            )
            catalog = None
    # Ack correlation is transport-agnostic (0.4.4): the bridge echoes every
    # level-changing command as a status frame on UDP/9761 whether the command
    # went out by UDP or HTTP, so both commanders verify against the tracker.
    ack_tracker = AckTracker()
    # Suppresses the bridge's SET_SCENE echo of scenes we fired ourselves, so
    # rako/room/N/scene doesn't double-publish (0.4.4).
    scene_guard = SceneEchoGuard()
    frame_log = FrameLog(settings.frame_log) if settings.frame_log is not None else None
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        log.info("stop signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    # Reconnect-with-backoff loop. aiomqtt does NOT auto-reconnect: a single
    # broker restart otherwise wedges the client forever -- every publish raises
    # "[code:4] client is not currently connected" and the only cure is bouncing
    # the container by hand. The whole session (client, commander, UDP listener,
    # subscriptions, consumer) is torn down and re-established on each reconnect.
    backoff_base = 1.0
    backoff_cap = 30.0
    backoff = backoff_base
    while not stop_event.is_set():
        udp_transport = None
        consumer = None
        worker = None
        heartbeat = None
        coalescer = None
        debouncer = None
        try:
            async with aiomqtt.Client(
                hostname=settings.mqtt.host,
                port=settings.mqtt.port,
                username=settings.mqtt.username,
                password=settings.mqtt.password,
                identifier=settings.mqtt.client_id,
            ) as mqtt_client, make_commander(
                settings.bridge,
                dry_run=settings.dry_run,
                ack_tracker=ack_tracker,
                frame_log=frame_log,
            ) as commander:
                log.info("connected to mqtt %s:%d", settings.mqtt.host, settings.mqtt.port)
                backoff = backoff_base  # a healthy connect resets the backoff

                async def publish_composite(light: RgbwLight, state: CompositeState) -> None:
                    await _publish_composite(mqtt_client, settings, light, state)

                debouncer = CompositeDebouncer(settings, cache, publish_composite)
                coalescer = Coalescer(commander)

                async def on_dropped(cmd: Command, attempts: int) -> None:
                    # A command produced no bridge echo after its retry budget:
                    # the bridge silently dropped it. Publish so HA can count /
                    # alert; non-retained (it's an event, not state).
                    await mqtt_client.publish(
                        mqtt_mod.bridge_dropped_topic(settings.mqtt.base_topic),
                        payload=mqtt_mod.encode_dropped_event(
                            cmd.room, cmd.channel, cmd.brightness, attempts
                        ),
                        qos=1,
                        retain=False,
                    )

                commander.on_dropped = on_dropped

                async def on_frame(
                    frame: StatusFrame, debouncer: CompositeDebouncer = debouncer
                ) -> None:
                    if frame.command == CommandType.SET_LEVEL:
                        cache.update(frame.room, frame.channel, frame.brightness)
                        ack_tracker.notify(frame.room, frame.channel)
                    # Room-level state publish (back-compat: rako/room/N brightness).
                    await _publish_channel_state(mqtt_client, settings, frame)
                    if frame.command == CommandType.SET_LEVEL:
                        await debouncer.maybe_schedule(frame.room, frame.channel)
                    elif frame.command == CommandType.SET_SCENE:
                        scene = frame.scene or 0
                        if scene_guard.suppress(frame.room, scene):
                            # The bridge echoing a scene WE just fired; state and
                            # the scene event were already published (0.4.4).
                            log.debug(
                                "suppressed duplicate scene echo room=%d scene=%d",
                                frame.room,
                                scene,
                            )
                            return
                        # Wall-plate (or echoed app) scene fire: sync predicted
                        # per-channel + composite state so HA reflects the new
                        # look. No-op if unknown.
                        await _publish_scene_state(
                            mqtt_client, settings, cache, catalog, frame.room, scene
                        )

                udp_transport = await listen_status(settings.bridge, on_frame, frame_log)

                # Subscribe to per-channel STATE topics first and drain retained
                # values into the cache before subscribing to /set topics, so the
                # cache is populated before the first command arrives. The cache
                # feeds the brightness-only colour-ratio reconstruction and (0.4.4)
                # the expect_ack no-op gating; an unprimed cache would mark every
                # command as expecting an echo and misreport no-ops as dropped.
                state_filter = mqtt_mod.channel_state_filter(settings.mqtt.base_topic)
                await mqtt_client.subscribe(state_filter, qos=1)
                log.info("subscribed (cache-prime): %s", state_filter)
                primed = await _drain_retained_state(mqtt_client, settings, cache, silence_sec=1.0)
                log.info("cache primed: %d channels seeded from retained state", primed)
                for topic in mqtt_mod.subscription_filters(settings.mqtt.base_topic):
                    await mqtt_client.subscribe(topic, qos=1)
                    log.info("subscribed: %s", topic)

                async def consume(coalescer: Coalescer = coalescer) -> None:
                    async for message in mqtt_client.messages:
                        try:
                            if await _maybe_prime_from_state_topic(settings, cache, message):
                                continue
                            await _handle_inbound(
                                settings,
                                coalescer,
                                cache,
                                message,
                                mqtt_client,
                                catalog,
                                scene_guard,
                            )
                        except Exception:
                            log.exception("error handling inbound %s", message.topic)

                async def beat() -> None:
                    # Liveness witness for the Docker HEALTHCHECK: the file's
                    # mtime only advances while an MQTT session is up, so a
                    # wedged/reconnecting bridge goes unhealthy within 60s.
                    while True:
                        HEARTBEAT_PATH.touch()
                        await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)

                consumer = asyncio.create_task(consume())
                worker = asyncio.create_task(coalescer.run())
                heartbeat = asyncio.create_task(beat())

                # Wait for either a deliberate shutdown or a session failure. A
                # dropped broker connection surfaces as MqttError out of the
                # consumer's message iterator, NOT here -- so race the tasks with
                # FIRST_COMPLETED and re-raise a failed task. Parking on
                # stop_event alone (the old behaviour) is exactly why a dead
                # client was never noticed.
                stop_waiter = asyncio.create_task(stop_event.wait())
                done, _ = await asyncio.wait(
                    {consumer, worker, stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                stop_waiter.cancel()
                for task in (consumer, worker):
                    if task in done and not task.cancelled() and task.exception():
                        raise task.exception()
                log.info("shutting down")
        except aiomqtt.MqttError as exc:
            if stop_event.is_set():
                break
            log.warning("mqtt connection lost (%s); reconnecting in %.0fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, backoff_cap)
        finally:
            if coalescer is not None:
                coalescer.stop()
            if debouncer is not None:
                # Un-fired timers would otherwise publish on the closed client
                # after reconnect.
                debouncer.cancel_pending()
            for task in (consumer, worker, heartbeat):
                if task is not None:
                    task.cancel()
            for task in (consumer, worker, heartbeat):
                if task is not None:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
            if udp_transport is not None:
                udp_transport.close()
    if frame_log is not None:
        frame_log.close()


def _setup_logging(debug: bool) -> None:
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=level,
    )
    logging.getLogger("aiomqtt").setLevel(logging.INFO if debug else logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def cli() -> None:
    parser = argparse.ArgumentParser(description="rako2mqtt: Rako <-> MQTT bridge")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--config",
        default=os.environ.get("RAKOMQTT_CONFIG", "/config/rakomqtt.yaml"),
        help="path to rakomqtt.yaml (default: /config/rakomqtt.yaml or $RAKOMQTT_CONFIG)",
    )
    parser.add_argument("--debug", action="store_true", default=os.environ.get("DEBUG") == "1")
    args = parser.parse_args()

    _setup_logging(args.debug)

    config_path = Path(args.config)
    if not config_path.is_file():
        log.error("config file not found: %s", config_path)
        sys.exit(1)
    settings = config.load(config_path)
    log.info(
        "starting rako2mqtt %s, %d rgbw lights, dry_run=%s",
        __version__,
        len(settings.lights),
        settings.dry_run,
    )

    try:
        asyncio.run(_run(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
