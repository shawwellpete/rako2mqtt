"""Topic routing and payload encoding tests."""

import json

from rako2mqtt import mqtt as mqtt_mod
from rako2mqtt.config import MqttConfig, RgbwLight


def _cfg() -> MqttConfig:
    return MqttConfig(host="mosquitto", base_topic="rako")


def test_parse_channel_set_topic():
    target = mqtt_mod.parse_set_topic(_cfg(), "rako/room/41/channel/3/set")
    assert isinstance(target, mqtt_mod.ChannelTarget)
    assert target.room == 41
    assert target.channel == 3


def test_parse_room_set_topic():
    target = mqtt_mod.parse_set_topic(_cfg(), "rako/room/41/set")
    assert isinstance(target, mqtt_mod.RoomTarget)
    assert target.room == 41


def test_parse_light_set_topic():
    target = mqtt_mod.parse_set_topic(_cfg(), "rako/light/kitchen_rgbw/set")
    assert isinstance(target, mqtt_mod.LightTarget)
    assert target.light_id == "kitchen_rgbw"


def test_parse_unrelated_topic_returns_none():
    assert mqtt_mod.parse_set_topic(_cfg(), "homeassistant/light/foo/set") is None


def test_parse_wrong_base_topic_returns_none():
    cfg = MqttConfig(host="mosquitto", base_topic="lighting")
    assert mqtt_mod.parse_set_topic(cfg, "rako/room/41/set") is None


def test_encode_composite_state_publishes_raw_values():
    # Color is published as the raw cache values, NOT normalised to peak 255.
    # If we normalised, HA's Color brightness slider would snap to 100% after
    # every user-driven brightness change (because max(color)/255 = 1.0).
    payload = mqtt_mod.encode_composite_state(59, (44, 34, 0, 59))
    parsed = json.loads(payload)
    assert parsed == {
        "state": "ON",
        "brightness": 59,
        "color_mode": "rgbw",
        "color": {"r": 44, "g": 34, "b": 0, "w": 59},
    }


def test_encode_composite_state_full_red_passes_through():
    payload = mqtt_mod.encode_composite_state(255, (255, 0, 0, 0))
    parsed = json.loads(payload)
    assert parsed == {
        "state": "ON",
        "brightness": 255,
        "color_mode": "rgbw",
        "color": {"r": 255, "g": 0, "b": 0, "w": 0},
    }


def test_encode_composite_state_off_when_zero_brightness():
    payload = mqtt_mod.encode_composite_state(0, (0, 0, 0, 0))
    parsed = json.loads(payload)
    assert parsed["state"] == "OFF"
    assert parsed["brightness"] == 0
    assert parsed["color"] == {"r": 0, "g": 0, "b": 0, "w": 0}


def test_encode_channel_state_off_at_zero():
    payload = mqtt_mod.encode_channel_state(0)
    parsed = json.loads(payload)
    assert parsed == {"state": "OFF", "brightness": 0}


def test_decode_set_payload_fills_brightness_for_on():
    data = mqtt_mod.decode_set_payload(b'{"state": "ON"}')
    assert data["brightness"] == 255


def test_decode_set_payload_fills_brightness_for_off():
    data = mqtt_mod.decode_set_payload(b'{"state": "OFF"}')
    assert data["brightness"] == 0


def test_decode_set_payload_rgbw_passthrough():
    raw = b'{"state": "ON", "brightness": 200, "color": {"r": 255, "g": 0, "b": 0, "w": 0}}'
    data = mqtt_mod.decode_set_payload(raw)
    assert data["color"]["r"] == 255
    assert data["brightness"] == 200


def test_composite_topics_use_light_id():
    light = RgbwLight(id="kitchen_rgbw", name="K", room=41, r=3, g=4, b=5, w=6)
    assert mqtt_mod.composite_state_topic("rako", light) == "rako/light/kitchen_rgbw/state"
    assert mqtt_mod.composite_set_topic("rako", light) == "rako/light/kitchen_rgbw/set"


def test_subscription_filters():
    assert mqtt_mod.subscription_filters("rako") == [
        "rako/room/+/set",
        "rako/room/+/channel/+/set",
        "rako/light/+/set",
    ]
