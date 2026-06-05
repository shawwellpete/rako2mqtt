"""Tests for the cache-priming helpers: parse_channel_state_topic + decode_channel_state."""

import json

from rako2mqtt import mqtt as mqtt_mod
from rako2mqtt.config import MqttConfig
from rako2mqtt.mqtt import ChannelTarget


def _cfg(base: str = "rako") -> MqttConfig:
    return MqttConfig(host="x", port=1, base_topic=base)


def test_parse_channel_state_topic_matches_per_channel():
    target = mqtt_mod.parse_channel_state_topic(_cfg(), "rako/room/45/channel/7")
    assert target == ChannelTarget(room=45, channel=7)


def test_parse_channel_state_topic_rejects_set_topic():
    # /set topics must not match the state-topic regex; they have their own handler.
    assert mqtt_mod.parse_channel_state_topic(_cfg(), "rako/room/45/channel/7/set") is None


def test_parse_channel_state_topic_rejects_room_state_topic():
    # Room-level state topic (no /channel/N suffix) is not what we prime from.
    assert mqtt_mod.parse_channel_state_topic(_cfg(), "rako/room/45") is None


def test_parse_channel_state_topic_rejects_wrong_base():
    # Different base_topic must not match.
    assert mqtt_mod.parse_channel_state_topic(_cfg("zigbee"), "rako/room/45/channel/7") is None


def test_decode_channel_state_normal_payload():
    raw = json.dumps({"state": "ON", "brightness": 87}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) == 87


def test_decode_channel_state_off_payload():
    raw = json.dumps({"state": "OFF", "brightness": 0}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) == 0


def test_decode_channel_state_clamps_high():
    raw = json.dumps({"brightness": 999}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) == 255


def test_decode_channel_state_clamps_negative():
    raw = json.dumps({"brightness": -5}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) == 0


def test_decode_channel_state_invalid_json_returns_none():
    assert mqtt_mod.decode_channel_state(b"{not-json") is None


def test_decode_channel_state_missing_brightness_returns_none():
    raw = json.dumps({"state": "ON"}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) is None


def test_decode_channel_state_string_brightness_returns_none():
    raw = json.dumps({"brightness": "loud"}).encode("utf-8")
    assert mqtt_mod.decode_channel_state(raw) is None


def test_channel_state_filter_matches_subscription_format():
    # Must match the subscribe-time wildcard pattern used in main._run.
    assert mqtt_mod.channel_state_filter("rako") == "rako/room/+/channel/+"
