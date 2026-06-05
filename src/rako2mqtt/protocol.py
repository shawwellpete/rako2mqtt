"""Rako bridge protocol primitives.

Verified against rakomqtt (marengaz) and Rako Bridge API doc Rev 2.2.0.

Incoming UDP status frames arrive on port 9761 from the bridge:
    [0x53='S'][len+5][?][room][channel][cmd][data0][data1=brightness]...

Outgoing commands go via HTTP GET to http://<bridge>/rako.cgi with query params
room, ch, lev or sc. UDP outbound is documented as future work, see DEPLOYMENT.md.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


class CommandType(enum.IntEnum):
    OFF = 0
    SC1_LEGACY = 3
    SC2_LEGACY = 4
    SC3_LEGACY = 5
    SC4_LEGACY = 6
    LEVEL_SET_LEGACY = 12
    SET_SCENE = 49
    SET_LEVEL = 52


_SCENE_TO_LEGACY = {
    1: CommandType.SC1_LEGACY,
    2: CommandType.SC2_LEGACY,
    3: CommandType.SC3_LEGACY,
    4: CommandType.SC4_LEGACY,
    0: CommandType.OFF,
}
_LEGACY_TO_SCENE = {v: k for k, v in _SCENE_TO_LEGACY.items()}

_SCENE_BRIGHTNESS = {1: 255, 2: 192, 3: 128, 4: 64, 0: 0}


class DecodeError(Exception):
    pass


@dataclass(frozen=True)
class StatusFrame:
    room: int
    channel: int
    command: CommandType
    brightness: int
    scene: int | None = None

    @classmethod
    def decode(cls, raw: bytes) -> StatusFrame:
        if len(raw) < 7 or raw[0] != ord("S"):
            raise DecodeError(f"unsupported frame: first byte={raw[0:1]!r}, len={len(raw)}")
        try:
            data_length = raw[1] - 5
            room = raw[3]
            channel = raw[4]
            command = CommandType(raw[5])
        except (ValueError, IndexError) as exc:
            raise DecodeError(f"frame header parse failed: {exc}") from exc
        data = raw[6 : 6 + data_length]
        if command in (CommandType.SET_LEVEL, CommandType.LEVEL_SET_LEGACY):
            if len(data) < 2:
                raise DecodeError(f"SET_LEVEL frame missing brightness byte: data={data!r}")
            return cls(
                room=room,
                channel=channel,
                command=CommandType.SET_LEVEL,
                brightness=data[1],
            )
        if command == CommandType.SET_SCENE:
            if len(data) < 2:
                raise DecodeError(f"SET_SCENE frame missing scene byte: data={data!r}")
            scene = data[1]
        else:
            scene = _LEGACY_TO_SCENE.get(command)
            if scene is None:
                raise DecodeError(f"unhandled scene command: {command!r}")
        # Map the reported scene to an HA brightness. Only scenes 0-4 have a
        # defined brightness; any other scene byte (a LAN frame can carry 0-255)
        # is treated as on/off so a malformed or higher-numbered scene cannot
        # raise an uncaught KeyError in the UDP receive callback.
        brightness = _SCENE_BRIGHTNESS.get(scene, 255 if scene else 0)
        return cls(
            room=room,
            channel=channel,
            command=CommandType.SET_SCENE,
            scene=scene,
            brightness=brightness,
        )


@dataclass(frozen=True)
class Command:
    """A bridge command derived from an MQTT /set message."""

    room: int
    channel: int
    brightness: int | None = None
    scene: int | None = None

    def http_params(self) -> dict[str, int]:
        if self.scene is not None:
            return {"room": self.room, "ch": self.channel, "sc": self.scene}
        # Clamp to 0-255 to match the UDP encoder, so an out-of-range brightness
        # from an MQTT /set payload can never be forwarded raw to the bridge.
        lev = max(0, min(255, int(self.brightness or 0)))
        return {"room": self.room, "ch": self.channel, "lev": lev}

    def to_udp_bytes(self) -> bytes:
        """Encode for UDP send to the bridge on port 9761.

        Frame: [0x52='R', length, room_hi, room_lo, channel, command, flags=0, value, crc]
        CRC = (256 - sum(length..value)) & 0xFF; sum-mod-256 of length+payload+crc == 0.
        """
        if self.scene is not None:
            command_byte = CommandType.SET_SCENE.value
            value = int(self.scene) & 0xFF
        else:
            command_byte = CommandType.SET_LEVEL.value
            value = max(0, min(255, int(self.brightness or 0)))
        room_hi = (self.room >> 8) & 0xFF
        room_lo = self.room & 0xFF
        payload = bytes([room_hi, room_lo, self.channel & 0xFF, command_byte, 0x00, value])
        length = len(payload) + 1  # +1 for the CRC byte that follows the payload
        body_for_crc = bytes([length]) + payload
        crc = (256 - (sum(body_for_crc) & 0xFF)) & 0xFF
        return bytes([0x52]) + body_for_crc + bytes([crc])


def brightness_to_scene(brightness: int) -> int:
    """Map an HA brightness (0-255) to the nearest Rako scene number.

    Used when HA sends a room-level (channel=0) command, which the bridge expects as a scene.
    """
    if brightness >= 224:
        return 1
    if brightness >= 160:
        return 2
    if brightness >= 96:
        return 3
    if brightness >= 1:
        return 4
    return 0
