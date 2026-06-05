"""0.4.2: channel-0 (room 'all') OFF must sync per-channel + composite state.

A write to channel 0 is a Rako room-level command: the bridge physically moves
every channel in the room but only echoes channel 0, so before 0.4.2 the
individual channel + composite RGBW entities stayed stale (lights off, HA still
ON). The fix mirrors a channel-0 OFF through the scene-0 state path.
"""

from __future__ import annotations

import json

from rako2mqtt.config import BridgeConfig, MqttConfig, RgbwLight, Settings
from rako2mqtt.main import _handle_inbound
from rako2mqtt.scenes import parse_rako_xml
from rako2mqtt.state import ChannelCache

# Dining room 45: downlights ch1, arch ch2, RGBW ch7-10. Scene 1 has real levels.
XML = """<rako><rooms><Room id="45">
  <Channel id="1"><Levels>86000000000000000000000000000000</Levels></Channel>
  <Channel id="7"><Levels>3C000000000000000000000000000000</Levels></Channel>
  <Channel id="8"><Levels>18000000000000000000000000000000</Levels></Channel>
  <Channel id="9"><Levels>00000000000000000000000000000000</Levels></Channel>
  <Channel id="10"><Levels>3A000000000000000000000000000000</Levels></Channel>
</Room></rooms></rako>"""

DINING = RgbwLight(id="dining_room_rgbw", name="Dining RGBW", room=45, r=7, g=8, b=9, w=10)


def _settings() -> Settings:
    return Settings(bridge=BridgeConfig(host="x"), mqtt=MqttConfig(host="y"), lights=[DINING])


class _FakeClient:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def publish(self, topic, payload=None, qos=0, retain=False):
        p = payload.decode() if isinstance(payload, (bytes, bytearray)) else payload
        self.published.append((topic, p))


class _FakeCoalescer:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, list]] = []

    async def submit(self, key, commands):
        self.submitted.append((key, commands))


class _Msg:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


async def test_channel0_off_syncs_all_channels_and_composite() -> None:
    cat = parse_rako_xml(XML)
    cache = ChannelCache()
    # Pretend the room is currently ON (scene 1 levels) so we can see them cleared.
    for ch, lev in ((1, 134), (7, 60), (8, 24), (10, 58)):
        cache.update(45, ch, lev)
    client = _FakeClient()
    coalescer = _FakeCoalescer()
    msg = _Msg("rako/room/45/channel/0/set", b'{"state":"OFF"}')

    await _handle_inbound(_settings(), coalescer, cache, msg, client, cat)

    pub = dict(client.published)
    # Every known room channel republished OFF...
    for ch in (1, 7, 8, 9, 10):
        topic = f"rako/room/45/channel/{ch}"
        assert topic in pub, f"missing per-channel state for ch{ch}"
        assert json.loads(pub[topic])["state"] == "OFF"
    # ...and the composite RGBW entity OFF.
    comp = pub.get("rako/light/dining_room_rgbw/state")
    assert comp is not None, "composite RGBW state not published on channel-0 OFF"
    cj = json.loads(comp)
    assert cj["state"] == "OFF"
    assert cj["color"] == {"r": 0, "g": 0, "b": 0, "w": 0}
    # Cache zeroed for the room.
    assert cache.get(45, 7) == 0
    # The actual channel-0 command is still forwarded to the bridge.
    assert coalescer.submitted, "channel-0 command was not submitted to the bridge"


async def test_channel0_on_invalidates_cache_no_false_state() -> None:
    # "All ON" has no single defined per-channel level: we must NOT publish bogus
    # per-channel state, just drop the stale cache and let real frames repopulate.
    cat = parse_rako_xml(XML)
    cache = ChannelCache()
    cache.update(45, 7, 99)
    client = _FakeClient()
    coalescer = _FakeCoalescer()
    msg = _Msg("rako/room/45/channel/0/set", b'{"state":"ON"}')

    await _handle_inbound(_settings(), coalescer, cache, msg, client, cat)

    # No per-channel/composite state should be invented for an all-ON.
    assert not any(t.startswith("rako/room/45/channel/") for t, _ in client.published)
    assert not any(t.endswith("/state") for t, _ in client.published)
    assert cache.get(45, 7) == 0  # invalidated
    assert coalescer.submitted
