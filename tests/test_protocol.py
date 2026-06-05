"""Decoder tests built from real frames seen in production."""

import pytest

from rako2mqtt.protocol import (
    Command,
    CommandType,
    DecodeError,
    StatusFrame,
    brightness_to_scene,
)


def _frame(room: int, channel: int, cmd: int, *data: int) -> bytes:
    # mirrors the byte layout the existing rakomqtt watcher parses:
    #   [0]=S, [1]=len+5, [2]=?, [3]=room, [4]=channel, [5]=cmd, [6..]=data
    body = bytes([ord("S"), len(data) + 5, 0, room, channel, cmd]) + bytes(data)
    return body


def test_decode_set_level_kitchen_red_full_brightness():
    # kitchen room=41, ch=3 (RGB-R), brightness 255
    raw = _frame(41, 3, CommandType.SET_LEVEL.value, 0x00, 255)
    frame = StatusFrame.decode(raw)
    assert frame.room == 41
    assert frame.channel == 3
    assert frame.command == CommandType.SET_LEVEL
    assert frame.brightness == 255


def test_decode_set_level_off():
    raw = _frame(49, 6, CommandType.SET_LEVEL.value, 0x00, 0)
    frame = StatusFrame.decode(raw)
    assert frame.brightness == 0


def test_decode_legacy_level_set_treated_as_set_level():
    raw = _frame(45, 7, CommandType.LEVEL_SET_LEGACY.value, 0x00, 128)
    frame = StatusFrame.decode(raw)
    assert frame.command == CommandType.SET_LEVEL
    assert frame.brightness == 128


def test_decode_legacy_scene_button_sc2():
    # SC2_LEGACY -> scene 2 -> brightness 192
    raw = _frame(41, 0, CommandType.SC2_LEGACY.value, 0x00, 0x00)
    frame = StatusFrame.decode(raw)
    assert frame.command == CommandType.SET_SCENE
    assert frame.scene == 2
    assert frame.brightness == 192


def test_decode_set_scene_explicit():
    # SET_SCENE with scene 1 in data[1]
    raw = _frame(41, 0, CommandType.SET_SCENE.value, 0x00, 1)
    frame = StatusFrame.decode(raw)
    assert frame.scene == 1
    assert frame.brightness == 255


def test_decode_set_scene_unknown_scene_byte_no_keyerror():
    # A LAN frame can carry any scene byte 0-255. Scenes outside 0-4 have no
    # defined brightness; decode must not raise KeyError (regression for the
    # uncaught-exception-in-UDP-callback DoS), and should treat them as "on".
    raw = _frame(41, 0, CommandType.SET_SCENE.value, 0x00, 7)
    frame = StatusFrame.decode(raw)
    assert frame.scene == 7
    assert frame.brightness == 255


def test_decode_off_legacy():
    raw = _frame(41, 0, CommandType.OFF.value, 0x00, 0x00)
    frame = StatusFrame.decode(raw)
    assert frame.scene == 0
    assert frame.brightness == 0


def test_decode_rejects_non_status_frame():
    raw = b"X\x05\x00\x29\x03\x34\x00\xFF"
    with pytest.raises(DecodeError):
        StatusFrame.decode(raw)


def test_decode_rejects_short_frame():
    with pytest.raises(DecodeError):
        StatusFrame.decode(b"S\x05")


def test_command_http_params_channel_level():
    cmd = Command(room=41, channel=3, brightness=200)
    assert cmd.http_params() == {"room": 41, "ch": 3, "lev": 200}


def test_command_http_params_scene():
    cmd = Command(room=41, channel=0, scene=2)
    assert cmd.http_params() == {"room": 41, "ch": 0, "sc": 2}


def test_command_http_params_clamps_brightness():
    # An out-of-range brightness from an MQTT /set payload must not be forwarded
    # raw over the HTTP transport; it is clamped to 0-255 like the UDP encoder.
    assert Command(room=41, channel=3, brightness=999).http_params()["lev"] == 255
    assert Command(room=41, channel=3, brightness=-5).http_params()["lev"] == 0


def _crc_valid(frame: bytes) -> bool:
    # sum(length..CRC) mod 256 should be 0 for a valid request frame
    return sum(frame[1:]) % 256 == 0


def test_udp_set_level_kitchen_red_full():
    # Hand-computed: room=41 (0x29), ch=3, SET_LEVEL=0x34, flags=0, level=255 (0xFF)
    # Frame: [0x52, len=7, 0x00, 0x29, 0x03, 0x34, 0x00, 0xFF, CRC]
    # sum(7+0+41+3+52+0+255) = 358; CRC = (256 - (358 & 0xFF)) & 0xFF = 154 = 0x9A
    cmd = Command(room=41, channel=3, brightness=255)
    frame = cmd.to_udp_bytes()
    assert frame == bytes([0x52, 0x07, 0x00, 0x29, 0x03, 0x34, 0x00, 0xFF, 0x9A])
    assert _crc_valid(frame)


def test_udp_set_level_off():
    cmd = Command(room=49, channel=6, brightness=0)
    frame = cmd.to_udp_bytes()
    # [0x52, 7, 0, 49, 6, 0x34, 0, 0, CRC]; sum(7+0+49+6+52+0+0)=114; CRC=(256-114)=142=0x8E
    assert frame == bytes([0x52, 0x07, 0x00, 0x31, 0x06, 0x34, 0x00, 0x00, 0x8E])
    assert _crc_valid(frame)


def test_udp_set_scene_room_level():
    # room=41, ch=0 (all), SET_SCENE=0x31, flags=0, scene=2
    cmd = Command(room=41, channel=0, scene=2)
    frame = cmd.to_udp_bytes()
    # [0x52, 7, 0, 41, 0, 0x31, 0, 2, CRC]; sum(7+0+41+0+49+0+2)=99; CRC=(256-99)=157=0x9D
    assert frame == bytes([0x52, 0x07, 0x00, 0x29, 0x00, 0x31, 0x00, 0x02, 0x9D])
    assert _crc_valid(frame)


def test_udp_clamps_brightness_to_byte():
    over = Command(room=41, channel=3, brightness=999).to_udp_bytes()
    under = Command(room=41, channel=3, brightness=-5).to_udp_bytes()
    assert over[7] == 255
    assert under[7] == 0
    assert _crc_valid(over)
    assert _crc_valid(under)


def test_udp_room_id_above_255_uses_high_byte():
    # room 300 = 0x012C, hi=0x01 lo=0x2C
    cmd = Command(room=300, channel=1, brightness=100)
    frame = cmd.to_udp_bytes()
    assert frame[2] == 0x01
    assert frame[3] == 0x2C
    assert _crc_valid(frame)


@pytest.mark.parametrize(
    "brightness, scene",
    [
        (0, 0),
        (1, 4),
        (95, 4),
        (96, 3),
        (159, 3),
        (160, 2),
        (223, 2),
        (224, 1),
        (255, 1),
    ],
)
def test_brightness_to_scene_windows(brightness, scene):
    assert brightness_to_scene(brightness) == scene
