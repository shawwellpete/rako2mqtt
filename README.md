# rako2mqtt

An async Python bridge between a [Rako](https://rakocontrols.com/) lighting system
and MQTT, with first-class Home Assistant support including native RGBW.

It is a clean-room successor to [marengaz/rakomqtt](https://github.com/marengaz/rakomqtt),
which has been unmaintained since 2020. Your existing `rako/...` MQTT topics keep
working, so it is a drop-in replacement on the topic layer.

## Why this exists

The old bridge had three pain points this one fixes:

1. **No command-queue saturation under bursts.** The old commander sent each Rako
   command with a synchronous `requests.post()` and a multi-second timeout, so a
   burst of 10 commands serialised into tens of seconds. rako2mqtt fires commands
   concurrently with `asyncio.gather()`, so an RGBW fixture's four channels go out
   together.
2. **Native RGBW.** A colour fixture wired across four Rako channels is exposed as
   one composite Home Assistant light (e.g. `light.lounge_rgbw`) with a real colour
   picker and a real state, instead of a dummy entity plus forwarding automations
   plus four per-channel entities. A few lines of config replace a pile of HA
   scripts.
3. **One process, one lifecycle.** A single async event loop, not a watcher and a
   commander started from a shell script that can silently diverge. A crash exits
   cleanly and Docker's restart policy brings the whole thing back.

## Features

- Async UDP listener for Rako status broadcasts and async commander (HTTP or UDP).
- Composite RGBW lights with debounced state recomposition.
- Plain dimmable rooms via scene-from-brightness, with no per-fixture config needed.
- Retained state and cache priming on boot, so HA shows correct state immediately.
- Ack-correlated retransmit on **both** transports: the bridge's status echo is
  treated as delivery confirmation, silently dropped commands are retried and,
  after the retry budget, reported on `{base}/bridge/dropped`.
- Optional JSONL frame log of every command sent and every status frame received,
  for post-incident forensics (the bridge keeps no history of its own).
- Backwards-compatible topic layout (see below).
- Tested with pytest (protocol decode, scene mapping, coalescing, state cache).

## Quick start

See **[SETUP.md](./SETUP.md)** for the full beginner-friendly guide (finding your
room/channel numbers, the Docker stack, and the Home Assistant entities). In short:

```yaml
# docker-compose.yml
services:
  rako2mqtt:
    container_name: rako2mqtt
    build:
      context: https://github.com/shawwellpete/rako2mqtt.git
    network_mode: host        # required: Rako broadcasts UDP on :9761
    restart: unless-stopped
    env_file: [./.env]
    volumes:
      - ./rakomqtt.yaml:/config/rakomqtt.yaml:ro
```

Copy `rakomqtt.example.yaml` to `rakomqtt.yaml`, fill in your bridge and broker
details, create `.env` from `.env.example`, then `docker compose up -d`.

> **`network_mode: host` is required.** The Rako bridge announces light state with
> UDP broadcasts on port 9761, which a container on the default Docker bridge
> network never receives.

## Topic layout

Backwards-compatible with the original bridge. `{base}` is `base_topic` (default `rako`).

| Direction | Topic | Purpose |
|---|---|---|
| HA -> bridge | `{base}/room/{room}/set` | room-level scene (scene derived from brightness, or `{"scene": N}`) |
| HA -> bridge | `{base}/room/{room}/channel/{ch}/set` | per-channel level |
| bridge -> HA | `{base}/room/{room}` | room-level state |
| bridge -> HA | `{base}/room/{room}/channel/{ch}` | per-channel state |
| bridge -> HA | `{base}/room/{room}/scene` | scene-fire event, non-retained: `{"scene": N}` (wall plate or HA, published once per fire) |
| bridge -> HA | `{base}/bridge/dropped` | non-retained event when a command got no bridge echo after all retries: `{"room": R, "channel": C, "brightness": B, "attempts": N}` |

New composite topics for RGBW fixtures:

| Direction | Topic | Purpose |
|---|---|---|
| HA -> bridge | `{base}/light/{id}/set` | composite RGBW + brightness; fanned out to 4 channels |
| bridge -> HA | `{base}/light/{id}/state` | recomposed RGBW state from per-channel broadcasts |

## Diagnostics

The Rako bridge keeps no on-device history and confirms only that it *received*
a command, not that it *executed* it. rako2mqtt closes that gap two ways:

- **Drop detection.** Every level-changing command waits for the bridge's status
  echo on UDP/9761 (this works on the HTTP transport too — the echo is
  transport-independent). No echo means retransmit; still no echo after
  `max_retries` means a warning in the container log and an event on
  `{base}/bridge/dropped` that Home Assistant can count or alert on.
- **Frame log.** Enable the `frame_log:` section in `rakomqtt.yaml` (and mount a
  volume for it) to get a rotating JSONL file with one line per event: every tx
  command, every rx status frame — including wall-plate FADE/STOP presses that
  don't decode to a level — and every confirmed drop. "What happened to room 41
  channel 14 last night?" becomes:

  ```sh
  jq 'select(.room == 41 and .ch == 14)' data/frames.jsonl
  ```

What this cannot see: a command the bridge processed but the fixture never
acted on (RF loss on the last hop to a module with no feedback path). For that
you need an out-of-band witness such as power monitoring.

## Requirements

- A Rako bridge (RA-Bridge / WK-Bridge) on your LAN.
- An MQTT broker (e.g. Mosquitto).
- Docker, on a host on the same LAN as the bridge.
- Home Assistant with the MQTT integration (optional, but the main use case).

## Layout

```
rako2mqtt/
├── pyproject.toml             # package metadata
├── Dockerfile                 # python:3.12-slim
├── docker-compose.yml         # example stack (builds from GitHub)
├── rakomqtt.example.yaml      # config template; copy to rakomqtt.yaml
├── .env.example               # secrets template; copy to .env
├── src/rako2mqtt/
│   ├── protocol.py            # UDP frame decode, command params
│   ├── config.py              # config loader + validation
│   ├── state.py               # channel cache + RGBW debouncer
│   ├── bridge.py              # async UDP listener + async commander
│   ├── mqtt.py                # topic parsing + payload encoding
│   ├── scenes.py              # rako.xml / scene-level parsing
│   ├── events.py              # JSONL frame log (optional diagnostics)
│   ├── main.py                # async event loop
│   └── __main__.py            # `python -m rako2mqtt`
├── tests/                     # pytest (asyncio mode auto)
└── docs/
    ├── rakomqtt_schema.md     # config field reference
    └── wire_format.md         # Rako UDP/HTTP protocol notes
```

## Status

This started as a personal rewrite for one install and works reliably there. It is
shared in case it is useful to other Rako + Home Assistant users, for whom the
options are thin. Issues and pull requests are welcome, but maintenance is
best-effort, not guaranteed.

## Future work

- UDP outbound transport (the HTTP transport is the reliable default today).
- A `rako/cmd/flush` topic to interrupt a running effect loop.
- `rako.xml` auto-discovery on startup so new channels appear without editing config.

## Credits

Builds on the protocol work in [marengaz/rakomqtt](https://github.com/marengaz/rakomqtt).

## License

MIT. See [LICENSE](./LICENSE).
