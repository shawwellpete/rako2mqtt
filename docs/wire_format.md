# Rako wire format

Three transports are in play between this bridge and the Rako hub:

1. **UDP status broadcasts** (bridge -> us, port 9761): the watcher decodes these into MQTT state publishes.
2. **UDP outbound commands** (us -> bridge, port 9761): the default commander. Per-command latency ~1ms.
3. **HTTP commands** (us -> bridge, `GET /rako.cgi?...`): fallback. Bridge serialises at ~700ms/req.

Pick the outbound transport via `bridge.transport: udp|http` in `rakomqtt.yaml`. Default `udp`.

## 1. Incoming UDP status frames

Format (matches the verified decoder in `src/rako2mqtt/protocol.py:StatusFrame.decode`):

```
byte 0:  'S' (0x53)                — packet type marker
byte 1:  len + 5                   — payload size hint
byte 2:  reserved                  — observed always 0 but not asserted
byte 3:  room                      — Rako room id
byte 4:  channel                   — Rako channel id (0 = "all channels")
byte 5:  command                   — see CommandType enum below
byte 6:  data[0]                   — for SET_LEVEL: a flag/fade byte we ignore
byte 7:  data[1]                   — for SET_LEVEL: the brightness 0..255
byte 8+: more data                 — unused at the moment
```

### CommandType

| Name | Value | Notes |
|---|---|---|
| `OFF` | 0 | Treated as scene 0 (brightness 0). |
| `SC1_LEGACY` | 3 | Scene 1, brightness 255. |
| `SC2_LEGACY` | 4 | Scene 2, brightness 192. |
| `SC3_LEGACY` | 5 | Scene 3, brightness 128. |
| `SC4_LEGACY` | 6 | Scene 4, brightness 64. |
| `LEVEL_SET_LEGACY` | 12 | Older bridges; promoted to SET_LEVEL internally. |
| `SET_SCENE` | 49 | data[1] holds scene number. |
| `SET_LEVEL` | 52 | data[1] holds brightness. |

### Scene-to-brightness mapping

```
Scene 1 -> 255   (100%)
Scene 2 -> 192   (~75%)
Scene 3 -> 128   (~50%)
Scene 4 ->  64   (~25%)
Off     ->   0
```

This is the **outgoing** scaling Rako applies when you press a scene button. It's preserved verbatim from the upstream library so HA's brightness slider behaves the same way.

## 2. Outgoing UDP commands (default)

The Rako bridge accepts UDP datagrams on port 9761 (the same port it broadcasts status on). Format per the "Accessing the Rako Bridge" doc Rev 2.2.0:

```
byte 0:  'R' (0x52)
byte 1:  length      = (bytes from byte 2 to end inclusive of CRC) = data_len + 5
byte 2:  room hi     — high byte of the 10-bit room id
byte 3:  room lo     — low byte
byte 4:  channel     — 0 = "all channels in room"
byte 5:  command     — SET_LEVEL = 0x34 (52), SET_SCENE = 0x31 (49)
byte 6:  flags       — set to 0; no fade
byte 7:  value       — brightness 0..255 (SET_LEVEL) or scene number (SET_SCENE)
byte 8:  CRC         — (256 - sum(bytes[1..7])) & 0xFF
```

**CRC formula** includes the length byte (this differs from the receive frame, where CRC excludes it). `sum(bytes[1..end]) mod 256 == 0` for a valid frame.

`Command.to_udp_bytes()` in `protocol.py` builds the frame; `bridge.UdpCommander.send()` does an `asyncio.DatagramTransport.sendto()`.

The send returns as soon as the kernel queues the datagram. There is no application-layer ack. Status confirmation comes via the UDP broadcast on port 9761 — same observation pattern as before, just without the HTTP round-trip in the middle.

### Bridge per-command timing

Measured 2026-05-18 from rx-ack pattern: the bridge takes ~80-90ms to process a SET_LEVEL on its RF bus. Send the next datagram before that window closes and it is silently dropped — no NAK, the channel just doesn't change. At 50ms send spacing the bridge dropped exactly slots 2 and 4 of every 4-command RGBW batch; at 150ms all four land. Default `bridge.udp_inter_command_ms: 150` in `rakomqtt.yaml.example` accordingly.

For 4-command RGBW batches `main._commands_for_light()` (a) skips channels already at their target value per the broadcast cache (so e.g. a brightness-only tweak fires 1 command, not 4) and (b) sorts by descending target brightness so "ON" channels go before "OFF" channels — avoiding a visible dark frame mid-transition (e.g. RED→GREEN goes red → red+green → green, never via black).

## 3. Outgoing HTTP commands (fallback)

The bridge also exposes `/rako.cgi` accepting GET params:

| Param | Meaning | Used for |
|---|---|---|
| `room` | room id (int) | every command |
| `ch` | channel id (int, 0 = "all") | every command |
| `lev` | level 0..255 | per-channel commands |
| `sc` | scene 1..4, 0 for off | room-level commands |

`Command.http_params()` in `protocol.py` builds the dict; `bridge.HttpCommander.send()` does the GET.

The bridge responds 200 OK with body `"Success!"` or `"AOK"` when it accepts the command. **This is acknowledgment of receipt, not confirmation that the lights changed.** The bridge's HTTP handler serialises requests at ~700ms each, so 4 RGBW writes take ~3s wall clock even with `asyncio.gather()` fan-out. UDP is the default for that reason; HTTP stays available via `bridge.transport: http` for environments where UDP outbound is firewalled or behaving badly.

## Bridge feature thresholds

This bridge was developed against an RA-Bridge on firmware 2.5.0 (2019). The
features it relies on, and the firmware versions that introduced them:

- UDP status broadcasts: >= 1.2.2
- Level cache: >= 1.2.6
- Scene cache: supported on current firmware

Any reasonably modern bridge firmware meets these. You can read your own bridge's
host, MAC, and firmware from its `rako.xml` (`curl http://<bridge-ip>/rako.xml`).
