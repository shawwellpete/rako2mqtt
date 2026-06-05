# Setup guide

A step-by-step setup for connecting a Rako lighting system to Home Assistant over
MQTT. No prior experience with this bridge is assumed. If you are comfortable with
Docker and Home Assistant you should be running in under an hour.

If you are migrating from the old `marengaz/rakomqtt`, your existing `rako/...`
MQTT topics keep working unchanged, so your current Home Assistant entities will
not break.

---

## 1. What you need first

| Thing | Notes |
|---|---|
| A Rako bridge | RA-Bridge or WK-Bridge on your LAN, with a fixed/reserved IP. This is the box that talks to your Rako wall plates. |
| An MQTT broker | [Mosquitto](https://mosquitto.org/) is the usual choice. The Home Assistant "Mosquitto broker" add-on works, or any broker on your network. |
| Home Assistant with the MQTT integration | Settings -> Devices & Services -> Add Integration -> MQTT, pointed at your broker. |
| Docker + Docker Compose | On the same LAN as the bridge. A NAS, a mini PC, or the HA host itself are all fine. |

You also need two facts about your network. Write them down now:

- **Bridge IP**, e.g. `192.168.1.50`
- **Broker IP + port**, e.g. `192.168.1.10:1883`, plus the MQTT username/password if your broker requires login.

---

## 2. Find your Rako room and channel numbers

The bridge addresses lights by **room number** and **channel number**. You need
these to fill in the config. Two ways to get them:

**Option A: fetch the bridge's own config file**

```bash
curl http://192.168.1.50/rako.xml -o rako.xml
```

Open `rako.xml`. Each `<Room>` has an `id` and a list of `<Channel>` entries with
their own `id` and name. That mapping is exactly what you put in the config below.

**Option B: the Rako app**

Use the official Rako app's "export" function to dump your setup, then read the
room/channel numbers from there.

For a normal dimmable room you only need the **room number**. For an RGBW fixture
(a colour strip wired across four Rako channels) you need the **four channel
numbers** for red, green, blue and white.

---

## 3. Create a working folder

You do **not** need to clone the repo or build anything by hand. Docker builds the
image straight from GitHub for you (see the compose file in step 5). All you create
locally is a folder with three small text files:

```
rakomqtt/
├── docker-compose.yml      # from step 5
├── rakomqtt.yaml           # from step 4a
└── .env                    # from step 4b (your MQTT password)
```

```bash
mkdir rakomqtt && cd rakomqtt
```

(Only clone the repo if you want to read or modify the source.)

---

## 4. Configure

Two files. One holds non-secret settings and is safe to keep; the other holds your
MQTT password and is git-ignored. Create both in the folder from step 3.

### 4a. `rakomqtt.yaml`

Create this file. A minimal config for one plain room and one RGBW strip:

```yaml
bridge:
  host: 192.168.1.50        # your bridge IP from step 1
  udp_port: 9761            # Rako default, leave as-is
  transport: http           # http is the reliable default; see "Transport" below
  ack_timeout_ms: 300
  max_retries: 2
  http_timeout_sec: 2.0

mqtt:
  host: 192.168.1.10        # your broker IP
  port: 1883
  # username/password come from .env, not here
  client_id: rakomqtt
  base_topic: rako          # the topic prefix; "rako" is the convention
  retain: true

# RGBW fixtures only. Plain dimmable rooms need NO entry here; they work
# automatically through the rako/room/{room}/set topic (see step 6).
lights:
  - id: lounge_rgbw         # becomes light.lounge_rgbw in HA
    name: Lounge RGBW
    room: 9                 # the Rako room number for this strip
    type: rgbw
    channels: { r: 3, g: 4, b: 5, w: 6 }   # the four channel numbers

rgbw_debounce_ms: 50        # coalesces the 4 channel updates into one HA state
dry_run: false              # set true to log commands without sending them
```

### 4b. `.env` (secrets)

Create this file alongside `rakomqtt.yaml`:

```
MQTT_HOST=192.168.1.10
MQTT_PORT=1883
MQTT_USERNAME=your_mqtt_user
MQTT_PASSWORD=your_mqtt_password
```

Values in `.env` override the matching keys in `rakomqtt.yaml`, so you can keep all
secrets out of the YAML. `.env` is in `.gitignore`; never commit it.

---

## 5. Create the compose file and start

`docker-compose.yml`. There is no separate build step: the `build.context` points
at the GitHub repo, so `docker compose up` clones and builds the image for you on
first run.

```yaml
services:
  rakomqtt:
    container_name: rakomqtt
    build:
      context: https://github.com/shawwellpete/rako2mqtt.git   # builds straight from GitHub
    # Once a prebuilt image is published you can delete the `build:` block above
    # and use this instead, which skips the build entirely:
    #   image: ghcr.io/shawwellpete/rako2mqtt:latest
    network_mode: host        # REQUIRED, see note below
    restart: unless-stopped
    environment:
      - TZ=Europe/London
    env_file:
      - ./.env
    volumes:
      - ./rakomqtt.yaml:/config/rakomqtt.yaml:ro
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "5"
```

Start it:

```bash
docker compose up -d        # first run builds the image from GitHub; takes a minute
docker compose logs -f
```

To pick up a new version later, rebuild from the latest commit:

```bash
docker compose build --pull --no-cache && docker compose up -d
```

You are looking for lines like:

```
connected to mqtt 192.168.1.10:1883
listening for Rako status frames on udp/9761
```

> **Why `network_mode: host` is required.** The Rako bridge announces light state
> by sending UDP **broadcast** packets on port 9761. A container on Docker's default
> bridge network does not receive LAN broadcasts, so the bridge would never see your
> light states update. Host networking puts the container directly on your LAN so it
> hears those broadcasts. This also means the host must not already have something
> else bound to UDP 9761.

Press Ctrl-C to stop following the logs (the container keeps running).

---

## 6. Wire up Home Assistant

Add MQTT light entities so HA can control your Rako lights. Put this in your HA
`configuration.yaml` (or a file you `!include` for MQTT). After saving, reload via
**Developer Tools -> YAML -> Reload Manual MQTT** (no full restart needed).

### A plain dimmable room

```yaml
mqtt:
  light:
    - name: Lounge
      unique_id: rako_room_9
      schema: json
      command_topic: rako/room/9/set      # rako/room/{room}/set
      state_topic: rako/room/9            # rako/room/{room}
      brightness: true
      retain: true
```

The bridge derives the Rako scene from the brightness you set, so a normal
brightness slider just works. (No entry in `rakomqtt.yaml` is needed for plain
rooms.)

### An RGBW strip

This matches the `lights:` entry you added in step 4a. The `id` in the topic is the
`lights[].id` from your config.

```yaml
mqtt:
  light:
    - name: Lounge RGBW
      unique_id: rako_lounge_rgbw
      schema: json
      command_topic: rako/light/lounge_rgbw/set     # rako/light/{id}/set
      state_topic: rako/light/lounge_rgbw/state      # rako/light/{id}/state
      brightness: true
      supported_color_modes: ["rgbw"]
      retain: true
```

One composite `light.lounge_rgbw` entity now drives all four channels. You do not
need per-channel dummy entities or forwarding automations.

---

## 7. Verify

1. In HA, the entities you added should show a real state (not "unavailable").
2. Press a physical Rako wall plate. The matching HA entity should update within
   about a second (this proves inbound UDP broadcasts are being received).
3. From HA, turn a light on and change its brightness/colour. Watch
   `docker compose logs -f`: you should see the command go out, and for an RGBW
   light, four channel commands fan out together.

If all three work, you are done.

---

## 8. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `connected to mqtt` never appears | Wrong broker IP/port, or wrong MQTT username/password in `.env`. Check `docker compose logs`. |
| Commands work but HA state never updates from wall plates | The container is not receiving UDP broadcasts. Confirm `network_mode: host` is set and the container host is on the **same subnet** as the bridge. VLAN segregation between the host and the bridge will block broadcasts. |
| `address already in use` on udp/9761 | Another process (often an old copy of this bridge, or the legacy `marengaz/rakomqtt`) is already bound to 9761. Stop it first. |
| Lights respond slowly or miss commands | See "Transport" below. The default `http` transport is the reliable choice. |
| RGBW colour slider snaps back to 100% | You are on an old build; this was fixed by publishing raw colour values. Rebuild from latest. |
| Nothing happens at all | Set `dry_run: true` in `rakomqtt.yaml` and restart. Every intended command is then logged without being sent, so you can confirm topics and config are right before involving the hardware. |

### Transport: http vs udp

The bridge accepts commands two ways. `transport: http` (the default) sends each
command as an HTTP request and waits for the bridge's acknowledgement, which is
reliable. `transport: udp` is lower-latency but, on some bridge firmware, drops
commands during bursts. Start with `http`. Only try `udp` if you specifically need
the latency and are willing to test it against your own bridge.

---

## 9. Topic reference

If you want to integrate from Node-RED, scripts, or another system, these are the
topics the bridge uses. `{base}` is `base_topic` from your config (default `rako`).

| Direction | Topic | Payload |
|---|---|---|
| HA -> bridge | `{base}/room/{room}/set` | `{"state":"ON","brightness":255}` or `{"scene":2}` |
| HA -> bridge | `{base}/room/{room}/channel/{ch}/set` | `{"state":"ON","brightness":128}` |
| HA -> bridge | `{base}/light/{id}/set` | RGBW JSON (HA's json light schema) |
| bridge -> HA | `{base}/room/{room}` | `{"state":"ON","brightness":N}` |
| bridge -> HA | `{base}/room/{room}/channel/{ch}` | `{"state":"ON","brightness":N}` |
| bridge -> HA | `{base}/light/{id}/state` | `{"state":"ON","brightness":N,"color_mode":"rgbw","color":{...}}` |
| bridge -> HA | `{base}/room/{room}/scene` | `{"scene":N}` (fired on every scene change; useful for mirroring non-Rako lights) |
