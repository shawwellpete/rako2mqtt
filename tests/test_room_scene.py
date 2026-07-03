"""Tests for room-level scene resolution (0.4.0 Way B explicit scene payload)."""

import json

from rako2mqtt.config import BridgeConfig, MqttConfig, Settings
from rako2mqtt.main import _commands_for_room, _handle_inbound, _scene_from_room_payload
from rako2mqtt.mqtt import RoomTarget
from rako2mqtt.protocol import Command
from rako2mqtt.state import ChannelCache


def test_commands_for_room_brightness_bucket_fallback() -> None:
    cmds = _commands_for_room(RoomTarget(room=45), {"brightness": 0})
    assert cmds == [Command(room=45, channel=0, scene=0)]
    cmds = _commands_for_room(RoomTarget(room=45), {"brightness": 255})
    assert cmds == [Command(room=45, channel=0, scene=1)]


def test_commands_for_room_explicit_scene_wins() -> None:
    # Way B: explicit scene overrides the brightness bucket.
    cmds = _commands_for_room(RoomTarget(room=41), {"scene": 2, "brightness": 255})
    assert cmds == [Command(room=41, channel=0, scene=2)]


def test_scene_from_room_payload() -> None:
    assert _scene_from_room_payload({"scene": 3}) == 3
    assert _scene_from_room_payload({"scene": 0}) == 0
    assert _scene_from_room_payload({"brightness": 255}) == 1  # bucket fallback
    assert _scene_from_room_payload({"scene": 99}) == 16  # clamped to MAX_SCENE
    assert _scene_from_room_payload({"scene": -5}) == 0  # clamped to floor


# --- 0.4.3 scene-event topic (rako/room/<N>/scene) ---------------------------

class _FakeClient:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, bool]] = []

    async def publish(self, topic, payload=None, qos=0, retain=False):
        p = payload.decode() if isinstance(payload, (bytes, bytearray)) else payload
        self.published.append((topic, p, retain))


class _FakeCoalescer:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, list]] = []

    async def submit(self, key, commands):
        self.submitted.append((key, commands))


class _Msg:
    def __init__(self, topic: str, payload: bytes, retain: bool = False) -> None:
        self.topic = topic
        self.payload = payload
        self.retain = retain


def _settings() -> Settings:
    return Settings(bridge=BridgeConfig(host="x"), mqtt=MqttConfig(host="y"), lights=[])


async def test_room_command_publishes_scene_event() -> None:
    # HA-initiated room scene fire publishes the scene-event topic, non-retained,
    # even with no catalog (catalog=None -> dummy / Rako-less room).
    client = _FakeClient()
    msg = _Msg("rako/room/49/set", b'{"scene": 3}')
    await _handle_inbound(_settings(), _FakeCoalescer(), ChannelCache(), msg, client, None)
    assert ("rako/room/49/scene", json.dumps({"scene": 3}), False) in client.published


async def test_channel0_off_publishes_scene_event_zero() -> None:
    # A channel-0 OFF mirrors through the scene-0 path, so it must emit scene 0.
    client = _FakeClient()
    msg = _Msg("rako/room/61/channel/0/set", b'{"state":"OFF"}')
    await _handle_inbound(_settings(), _FakeCoalescer(), ChannelCache(), msg, client, None)
    assert ("rako/room/61/scene", json.dumps({"scene": 0}), False) in client.published


async def test_retained_set_is_ignored() -> None:
    # 0.4.3: a retained /set (broker boot-replay) must be ignored entirely —
    # no command submitted, no scene event published. Prevents the restart storm.
    client = _FakeClient()
    coalescer = _FakeCoalescer()
    msg = _Msg("rako/room/49/set", b'{"scene": 3}', retain=True)
    await _handle_inbound(_settings(), coalescer, ChannelCache(), msg, client, None)
    assert client.published == []
    assert coalescer.submitted == []


async def test_room_command_records_scene_in_guard() -> None:
    # 0.4.4: an HA-originated room scene must be recorded so the bridge's
    # SET_SCENE echo (verified double-fire, prod logs 2026-07-03) is suppressed.
    from rako2mqtt.state import SceneEchoGuard

    guard = SceneEchoGuard()
    client = _FakeClient()
    msg = _Msg("rako/room/49/set", b'{"scene": 3}')
    await _handle_inbound(_settings(), _FakeCoalescer(), ChannelCache(), msg, client, None, guard)
    assert guard.suppress(49, 3) is True


async def test_retained_set_does_not_record_in_guard() -> None:
    from rako2mqtt.state import SceneEchoGuard

    guard = SceneEchoGuard()
    client = _FakeClient()
    msg = _Msg("rako/room/49/set", b'{"scene": 3}', retain=True)
    await _handle_inbound(_settings(), _FakeCoalescer(), ChannelCache(), msg, client, None, guard)
    assert guard.suppress(49, 3) is False
