"""Config loader tests."""

import textwrap

import pytest

from rako2mqtt import config


def _write(tmp_path, content: str):
    path = tmp_path / "rakomqtt.yaml"
    path.write_text(textwrap.dedent(content))
    return path


def test_minimal_load(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge:
          host: 192.168.1.106
        mqtt:
          host: mosquitto
        """,
    )
    settings = config.load(path)
    assert settings.bridge.host == "192.168.1.106"
    assert settings.bridge.udp_port == 9761
    assert settings.mqtt.host == "mosquitto"
    assert settings.lights == []


def test_loads_all_five_rgbw_fixtures(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge:
          host: 192.168.1.106
        mqtt:
          host: mosquitto
          base_topic: rako
        lights:
          - id: kitchen_rgbw
            name: Kitchen RGBW
            room: 41
            type: rgbw
            channels: { r: 3, g: 4, b: 5, w: 6 }
          - id: dining_room_rgbw
            name: Dining Room RGBW
            room: 45
            type: rgbw
            channels: { r: 7, g: 8, b: 9, w: 10 }
          - id: family_room_rgbw
            name: Family Room RGBW
            room: 49
            type: rgbw
            channels: { r: 6, g: 7, b: 8, w: 9 }
          - id: lower_hallway_rgbw
            name: Lower Hallway Wine Store
            room: 61
            type: rgbw
            channels: { r: 3, g: 4, b: 5, w: 6 }
          - id: hall_pantry_rgbw
            name: Hall Pantry
            room: 61
            type: rgbw
            channels: { r: 7, g: 8, b: 9, w: 10 }
        """,
    )
    settings = config.load(path)
    assert len(settings.lights) == 5
    pantry = settings.light_for(61, 9)
    assert pantry is not None and pantry.id == "hall_pantry_rgbw"
    wine = settings.light_for(61, 3)
    assert wine is not None and wine.id == "lower_hallway_rgbw"


def test_channel_collision_rejected(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge: { host: 192.168.1.106 }
        mqtt: { host: mosquitto }
        lights:
          - id: a
            name: A
            room: 41
            type: rgbw
            channels: { r: 3, g: 4, b: 5, w: 6 }
          - id: b
            name: B
            room: 41
            type: rgbw
            channels: { r: 6, g: 7, b: 8, w: 9 }
        """,
    )
    with pytest.raises(ValueError, match="channel collision"):
        config.load(path)


def test_env_overrides_password(tmp_path, monkeypatch):
    monkeypatch.setenv("MQTT_PASSWORD", "from-env")
    path = _write(
        tmp_path,
        """
        bridge: { host: 192.168.1.106 }
        mqtt: { host: mosquitto, password: from-yaml }
        """,
    )
    settings = config.load(path)
    assert settings.mqtt.password == "from-env"


def test_missing_required_key(tmp_path):
    path = _write(tmp_path, "mqtt: { host: mosquitto }\n")
    with pytest.raises(ValueError, match="bridge"):
        config.load(path)


def test_transport_defaults_to_udp(tmp_path):
    path = _write(tmp_path, "bridge: { host: 192.168.1.106 }\nmqtt: { host: mosquitto }\n")
    settings = config.load(path)
    assert settings.bridge.transport == "udp"
    assert settings.bridge.udp_inter_command_ms == 0


def test_transport_http_loads(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge: { host: 192.168.1.106, transport: http, http_timeout_sec: 6.0 }
        mqtt: { host: mosquitto }
        """,
    )
    settings = config.load(path)
    assert settings.bridge.transport == "http"
    assert settings.bridge.http_timeout_sec == 6.0


def test_transport_invalid_rejected(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge: { host: 192.168.1.106, transport: smoke-signal }
        mqtt: { host: mosquitto }
        """,
    )
    with pytest.raises(ValueError, match="transport"):
        config.load(path)


def test_non_rgbw_light_type_rejected(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge: { host: 192.168.1.106 }
        mqtt: { host: mosquitto }
        lights:
          - id: x
            name: X
            room: 41
            type: brightness
            channels: { r: 1, g: 2, b: 3, w: 4 }
        """,
    )
    with pytest.raises(ValueError, match="rgbw"):
        config.load(path)


def test_frame_log_defaults_to_disabled(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge:
          host: 192.168.1.106
        mqtt:
          host: mosquitto
        """,
    )
    assert config.load(path).frame_log is None


def test_frame_log_parses(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge:
          host: 192.168.1.106
        mqtt:
          host: mosquitto
        frame_log:
          path: /data/frames.jsonl
          max_bytes: 5000000
          backups: 3
        """,
    )
    settings = config.load(path)
    assert settings.frame_log is not None
    assert settings.frame_log.path == "/data/frames.jsonl"
    assert settings.frame_log.max_bytes == 5_000_000
    assert settings.frame_log.backups == 3


def test_frame_log_requires_path(tmp_path):
    path = _write(
        tmp_path,
        """
        bridge:
          host: 192.168.1.106
        mqtt:
          host: mosquitto
        frame_log:
          max_bytes: 5000000
        """,
    )
    with pytest.raises(ValueError, match="path"):
        config.load(path)
