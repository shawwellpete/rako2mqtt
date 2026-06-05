# rakomqtt.yaml field reference

## Top-level

| Key | Required | Type | Default | Notes |
|---|---|---|---|---|
| `bridge` | yes | mapping | | see below |
| `mqtt` | yes | mapping | | see below |
| `lights` | no | list[rgbw] | `[]` | RGBW fixture map. Plain channels need no entry. |
| `rgbw_debounce_ms` | no | int | `50` | Coalesce window for the 4 channel broadcasts after an HA RGBW write. |
| `dry_run` | no | bool | `false` | Log intended bridge commands without sending. |

## `bridge`

| Key | Required | Type | Default | Notes |
|---|---|---|---|---|
| `host` | yes | str | | Bridge IP or hostname. Overridable via `RAKO_BRIDGE_HOST` env. |
| `udp_port` | no | int | `9761` | Status broadcast port. |
| `http_timeout_sec` | no | float | `2.0` | Per-command timeout. Old container used 5s. |

## `mqtt`

| Key | Required | Type | Default | Notes |
|---|---|---|---|---|
| `host` | yes | str | | Override via `MQTT_HOST`. |
| `port` | no | int | `1883` | Override via `MQTT_PORT`. |
| `username` | no | str | none | Override via `MQTT_USERNAME`. |
| `password` | no | str | none | Override via `MQTT_PASSWORD`. Use the env var; don't commit secrets to YAML. |
| `client_id` | no | str | `rako2mqtt` | Mosquitto's client identifier. |
| `base_topic` | no | str | `rako` | All topics start with this. Don't change unless you also retopic HA. |
| `retain` | no | bool | `true` | Retain flag on state publishes. Off means HA cold-start sees `unavailable` until the first broadcast. |

## `lights[]`

One entry per RGBW fixture. Plain dimming/switch channels need no entry; rako2mqtt publishes their state automatically.

| Key | Required | Type | Notes |
|---|---|---|---|
| `id` | yes | str | Unique identifier. Used in the composite topic: `rako/light/{id}/state`. Must match `^[A-Za-z0-9_-]+$`. |
| `name` | yes | str | Human label, surfaced in logs. |
| `room` | yes | int | Rako room id (from rako.xml). |
| `type` | yes | str | Must be `rgbw`. Other types reserved for future use. |
| `channels` | yes | mapping | Sub-fields below. |

### `lights[].channels`

| Key | Required | Type | Notes |
|---|---|---|---|
| `r` | yes | int | Rako channel number for the red component. |
| `g` | yes | int | Green. |
| `b` | yes | int | Blue. |
| `w` | yes | int | White. |

A fixture's four channel numbers must be unique within its room. Two fixtures may share a room (e.g. Lower Hallway has both wine store and pantry on room 61).

## Validation rules

- Channel collisions are rejected at load time. Two fixtures can share a room, but not a channel.
- `lights[].type != "rgbw"` is currently rejected with a clear error. The schema reserves the field for future plain-channel naming.
- Missing required keys produce a `ValueError` with the path, e.g. `lights[2].channels: missing required key 'w'`.

## Env var overrides

The container reads `.env` via docker-compose. These vars override the corresponding YAML fields:

| Env var | Overrides |
|---|---|
| `RAKO_BRIDGE_HOST` | `bridge.host` |
| `MQTT_HOST` | `mqtt.host` |
| `MQTT_PORT` | `mqtt.port` |
| `MQTT_USERNAME` | `mqtt.username` |
| `MQTT_PASSWORD` | `mqtt.password` |

Keep secrets in `.env` (gitignored) and host configuration in `rakomqtt.yaml` (checked in).
