"""rakomqtt.yaml loader and schema validation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class BridgeConfig:
    host: str
    udp_port: int = 9761
    http_timeout_sec: float = 2.0
    transport: str = "udp"  # "udp" (default, fast) or "http" (fallback)
    udp_inter_command_ms: int = 0  # spacing between datagrams in a batch; 0 = fire all
    # ACK-based send-with-retry for UDP. The bridge echoes each SET_LEVEL as a
    # status frame on the same UDP port; treating that as an ack lets us
    # retransmit on packet loss instead of dropping commands silently.
    # ack_timeout_ms = 0 disables ack-wait (back to fire-and-forget). Default
    # 250ms is comfortable headroom over the bridge's measured 80-90ms per-cmd.
    ack_timeout_ms: int = 250
    max_retries: int = 2  # additional sends after the first if no ack arrives
    # Scene state sync (0.4.0): on a scene fire (HA- or wall-plate-triggered) the
    # bridge does not echo per-channel levels, so HA state goes stale. When enabled
    # we fetch the bridge's rako.xml once at boot and publish predicted per-channel +
    # composite RGBW state whenever a scene fires. Degrades to room-level brightness
    # publishing if the catalog can't be fetched/parsed.
    scene_state_sync: bool = True
    scene_catalog_url: str | None = None  # default: http://<host>/rako.xml
    scene_catalog_timeout_sec: float = 5.0


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int = 1883
    username: str | None = None
    password: str | None = None
    client_id: str = "rako2mqtt"
    base_topic: str = "rako"
    retain: bool = True


@dataclass(frozen=True)
class FrameLogConfig:
    """Structured JSONL frame log (0.4.4). One line per bridge-facing event:
    every tx command, every rx status frame (including undecodable ones), and
    every command dropped after exhausting ack retries. The forensic answer to
    "what happened to room R channel C at HH:MM" without DEBUG log noise.
    """

    path: str
    max_bytes: int = 10_000_000  # rotate when the file exceeds this
    backups: int = 2  # rotated files kept: frames.jsonl.1 .. .N


@dataclass(frozen=True)
class RgbwLight:
    id: str
    name: str
    room: int
    r: int
    g: int
    b: int
    w: int

    @property
    def channels(self) -> tuple[int, int, int, int]:
        return (self.r, self.g, self.b, self.w)

    def channel_role(self, channel: int) -> str | None:
        for role, ch in zip("rgbw", self.channels, strict=True):
            if ch == channel:
                return role
        return None


@dataclass(frozen=True)
class Settings:
    bridge: BridgeConfig
    mqtt: MqttConfig
    lights: list[RgbwLight] = field(default_factory=list)
    dry_run: bool = False
    rgbw_debounce_ms: int = 50
    frame_log: FrameLogConfig | None = None  # omit the frame_log: section to disable

    def light_for(self, room: int, channel: int) -> RgbwLight | None:
        for light in self.lights:
            if light.room == room and channel in light.channels:
                return light
        return None


def _require(d: dict, key: str, ctx: str):
    if key not in d:
        raise ValueError(f"rakomqtt.yaml: missing required key '{key}' in {ctx}")
    return d[key]


def _env_override(value: object, env_key: str) -> object:
    v = os.environ.get(env_key)
    return v if v is not None else value


def load(path: str | Path) -> Settings:
    raw = yaml.safe_load(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ValueError("rakomqtt.yaml must be a YAML mapping at the top level")

    bridge_raw = _require(raw, "bridge", "root")
    transport = str(bridge_raw.get("transport", "udp")).lower()
    if transport not in ("udp", "http"):
        raise ValueError(f"bridge.transport must be 'udp' or 'http', got {transport!r}")
    bridge = BridgeConfig(
        host=str(_env_override(_require(bridge_raw, "host", "bridge"), "RAKO_BRIDGE_HOST")),
        udp_port=int(bridge_raw.get("udp_port", 9761)),
        http_timeout_sec=float(bridge_raw.get("http_timeout_sec", 2.0)),
        transport=transport,
        udp_inter_command_ms=int(bridge_raw.get("udp_inter_command_ms", 0)),
        ack_timeout_ms=int(bridge_raw.get("ack_timeout_ms", 250)),
        max_retries=int(bridge_raw.get("max_retries", 2)),
        scene_state_sync=bool(bridge_raw.get("scene_state_sync", True)),
        scene_catalog_url=(
            str(bridge_raw["scene_catalog_url"]) if bridge_raw.get("scene_catalog_url") else None
        ),
        scene_catalog_timeout_sec=float(bridge_raw.get("scene_catalog_timeout_sec", 5.0)),
    )

    mqtt_raw = _require(raw, "mqtt", "root")
    mqtt = MqttConfig(
        host=str(_env_override(_require(mqtt_raw, "host", "mqtt"), "MQTT_HOST")),
        port=int(_env_override(mqtt_raw.get("port", 1883), "MQTT_PORT")),
        username=_env_override(mqtt_raw.get("username"), "MQTT_USERNAME") or None,
        password=_env_override(mqtt_raw.get("password"), "MQTT_PASSWORD") or None,
        client_id=str(mqtt_raw.get("client_id", "rako2mqtt")),
        base_topic=str(mqtt_raw.get("base_topic", "rako")).rstrip("/"),
        retain=bool(mqtt_raw.get("retain", True)),
    )

    lights_raw = raw.get("lights", []) or []
    lights: list[RgbwLight] = []
    for i, item in enumerate(lights_raw):
        if not isinstance(item, dict):
            raise ValueError(f"lights[{i}] must be a mapping")
        light_type = item.get("type", "rgbw")
        if light_type != "rgbw":
            # plain channels need no per-light config; they pass through automatically.
            raise ValueError(
                f"lights[{i}].type must be 'rgbw' for now; plain channels are handled transparently"
            )
        channels = _require(item, "channels", f"lights[{i}]")
        try:
            light = RgbwLight(
                id=str(_require(item, "id", f"lights[{i}]")),
                name=str(_require(item, "name", f"lights[{i}]")),
                room=int(_require(item, "room", f"lights[{i}]")),
                r=int(_require(channels, "r", f"lights[{i}].channels")),
                g=int(_require(channels, "g", f"lights[{i}].channels")),
                b=int(_require(channels, "b", f"lights[{i}].channels")),
                w=int(_require(channels, "w", f"lights[{i}].channels")),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"lights[{i}] invalid: {exc}") from exc
        lights.append(light)

    _validate_no_channel_overlap(lights)

    frame_log_raw = raw.get("frame_log")
    frame_log: FrameLogConfig | None = None
    if frame_log_raw:
        if not isinstance(frame_log_raw, dict):
            raise ValueError("rakomqtt.yaml: frame_log must be a mapping (path, max_bytes, backups)")
        frame_log = FrameLogConfig(
            path=str(_require(frame_log_raw, "path", "frame_log")),
            max_bytes=int(frame_log_raw.get("max_bytes", 10_000_000)),
            backups=int(frame_log_raw.get("backups", 2)),
        )

    return Settings(
        bridge=bridge,
        mqtt=mqtt,
        lights=lights,
        dry_run=bool(raw.get("dry_run", False)),
        rgbw_debounce_ms=int(raw.get("rgbw_debounce_ms", 50)),
        frame_log=frame_log,
    )


def _validate_no_channel_overlap(lights: list[RgbwLight]) -> None:
    seen: dict[tuple[int, int], str] = {}
    for light in lights:
        for ch in light.channels:
            key = (light.room, ch)
            if key in seen:
                raise ValueError(
                    f"RGBW channel collision: room {light.room} ch {ch} "
                    f"is claimed by both '{seen[key]}' and '{light.id}'"
                )
            seen[key] = light.id
