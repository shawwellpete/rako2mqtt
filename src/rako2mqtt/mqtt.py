"""MQTT topic routing and JSON payload helpers."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from .config import MqttConfig, RgbwLight

log = logging.getLogger(__name__)


# Inbound (HA -> rako2mqtt) topic patterns. We listen on both:
#   <base>/room/{room}/set                    -> room-level command (scene by brightness)
#   <base>/room/{room}/channel/{ch}/set       -> per-channel level
#   <base>/light/{id}/set                     -> RGBW composite (the only "new" topic)
_RX_ROOM = re.compile(r"^(?P<base>[^/]+)/room/(?P<room>\d+)/set$")
_RX_CHANNEL = re.compile(r"^(?P<base>[^/]+)/room/(?P<room>\d+)/channel/(?P<channel>\d+)/set$")
_RX_LIGHT = re.compile(r"^(?P<base>[^/]+)/light/(?P<id>[A-Za-z0-9_\-]+)/set$")
# State topic for cache priming (no /set suffix): per-channel state published by
# rako2mqtt itself, retained on the broker, used to seed ChannelCache at boot.
_RX_CHANNEL_STATE = re.compile(r"^(?P<base>[^/]+)/room/(?P<room>\d+)/channel/(?P<channel>\d+)$")


def subscription_filters(base: str) -> list[str]:
    return [
        f"{base}/room/+/set",
        f"{base}/room/+/channel/+/set",
        f"{base}/light/+/set",
    ]


def channel_state_filter(base: str) -> str:
    """One-shot subscription used to drain retained per-channel state at boot."""
    return f"{base}/room/+/channel/+"


def parse_channel_state_topic(config: MqttConfig, topic: str) -> ChannelTarget | None:
    """Parse a `<base>/room/N/channel/M` state-topic match. Returns None if not a state topic."""
    m = _RX_CHANNEL_STATE.match(topic)
    if m and m.group("base") == config.base_topic:
        return ChannelTarget(room=int(m.group("room")), channel=int(m.group("channel")))
    return None


def channel_state_topic(base: str, room: int, channel: int) -> str:
    return f"{base}/room/{room}/channel/{channel}"


def room_state_topic(base: str, room: int) -> str:
    return f"{base}/room/{room}"


def room_scene_topic(base: str, room: int) -> str:
    """Scene-event topic (0.4.3). Published (non-retained) on every scene fire
    so HA can mirror non-Rako (Zigbee) lights to the fired look."""
    return f"{base}/room/{room}/scene"


def bridge_dropped_topic(base: str) -> str:
    """Dropped-command event topic (0.4.4). Published (non-retained) when a
    command produced no bridge echo after its full retry budget — the bridge
    silently dropped it. HA can count these / alert on repeats."""
    return f"{base}/bridge/dropped"


def encode_dropped_event(room: int, channel: int, brightness: int | None, attempts: int) -> bytes:
    return json.dumps(
        {"room": room, "channel": channel, "brightness": brightness, "attempts": attempts}
    ).encode("utf-8")


def composite_state_topic(base: str, light: RgbwLight) -> str:
    return f"{base}/light/{light.id}/state"


def composite_set_topic(base: str, light: RgbwLight) -> str:
    return f"{base}/light/{light.id}/set"


def encode_channel_state(brightness: int) -> bytes:
    payload = {"state": "ON" if brightness > 0 else "OFF", "brightness": int(brightness)}
    return json.dumps(payload).encode("utf-8")


def encode_scene_event(scene: int) -> bytes:
    """Encode a scene-event payload: {"scene": N}. N is the fired Rako scene
    (0 = off)."""
    return json.dumps({"scene": int(scene)}).encode("utf-8")


def decode_channel_state(raw: bytes) -> int | None:
    """Inverse of encode_channel_state. Returns brightness (0-255) or None on failure.

    Used to drain retained per-channel state into the ChannelCache at boot.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    bri = data.get("brightness")
    try:
        return max(0, min(255, int(bri)))
    except (TypeError, ValueError):
        return None


def encode_composite_state(brightness: int, rgbw: tuple[int, int, int, int]) -> bytes:
    """Encode an RGBW composite state for HA's rgbw color mode.

    Publish the raw cache values directly as `color` (NOT normalised to peak 255)
    and `brightness` as the peak. HA's "Color brightness" slider derives its
    position from `max(color)/255`; normalising the publish made the slider snap
    back to 100% after every user adjustment because peak became 255. With raw
    values the slider stays where the user put it.
    """
    peak = max(rgbw)
    payload = {
        "state": "ON" if peak > 0 else "OFF",
        "brightness": int(peak),
        "color_mode": "rgbw",
        "color": {"r": int(rgbw[0]), "g": int(rgbw[1]), "b": int(rgbw[2]), "w": int(rgbw[3])},
    }
    return json.dumps(payload).encode("utf-8")


@dataclass(frozen=True)
class RoomTarget:
    room: int


@dataclass(frozen=True)
class ChannelTarget:
    room: int
    channel: int


@dataclass(frozen=True)
class LightTarget:
    light_id: str


def parse_set_topic(
    config: MqttConfig, topic: str
) -> RoomTarget | ChannelTarget | LightTarget | None:
    """Identify which kind of inbound /set topic this is. Returns None if unrecognised."""
    if (m := _RX_CHANNEL.match(topic)) and m.group("base") == config.base_topic:
        return ChannelTarget(room=int(m.group("room")), channel=int(m.group("channel")))
    if (m := _RX_ROOM.match(topic)) and m.group("base") == config.base_topic:
        return RoomTarget(room=int(m.group("room")))
    if (m := _RX_LIGHT.match(topic)) and m.group("base") == config.base_topic:
        return LightTarget(light_id=m.group("id"))
    return None


def decode_set_payload(raw: bytes) -> dict:
    """Decode a JSON /set payload. Tolerant of missing brightness per the original model:
    state=ON with no brightness -> brightness=255, state=OFF with no brightness -> 0.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not decode /set payload: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"/set payload must be a JSON object, got {type(data).__name__}")
    state = data.get("state")
    if state not in (None, "ON", "OFF"):
        raise ValueError(f"/set payload state must be ON or OFF, got {state!r}")
    if "scene" in data:
        # Way B: HA names the Rako scene explicitly (room/{N}/set with {"scene": 2})
        # instead of relying on the brightness->scene bucket mapping.
        try:
            scene = int(data["scene"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"/set payload scene must be an integer, got {data['scene']!r}") from exc
        if not 0 <= scene <= 16:
            raise ValueError(f"/set payload scene must be 0..16, got {scene}")
        data["scene"] = scene
    if "brightness" not in data:
        if state == "ON":
            data["brightness"] = 255
        elif state == "OFF":
            data["brightness"] = 0
    return data
