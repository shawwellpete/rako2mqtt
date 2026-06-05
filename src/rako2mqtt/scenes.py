"""Rako scene catalog: per-(room, scene) channel levels parsed from the bridge.

The Rako bridge serves its full room/channel/scene database as XML at
http://<bridge>/rako.xml. Each <Channel> carries a <Levels> hex string of 16
bytes: byte i (0-based) is that channel's level in scene i+1. We parse this into
a lookup so that when a scene fires (from HA OR a wall plate) we can publish the
resulting per-channel and composite RGBW state to HA WITHOUT the bridge having to
echo per-channel SET_LEVEL frames -- which it deliberately does NOT do after a
scene (see state.py / the cache.invalidate_room comment in main.py).

Source of truth stays in Rasoft / the bridge: re-tune a scene there, re-fetch
here (on bridge restart) and HA state stays correct with zero config changes.

Level interpretation note (v0.4.0): a <Levels> byte is taken LITERALLY as the
channel's 0-255 level in that scene. Rako sometimes uses 0xFF as a "channel not
in this scene / hold current" sentinel, but observed installs use literal ramps
(e.g. a ceiling channel F1/EF/E7/00 = bright/less/less/off), so literal is correct
here. If a specific scene ever publishes a wrong level for one channel, that is
the place to revisit.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger(__name__)

MAX_SCENE = 16  # bytes per <Levels> string; Rako scenes are 1..16 (0 = OFF)


def _parse_levels(hex_str: str) -> list[int]:
    """Decode a <Levels> hex string into a list of per-scene levels (scene 1..N).

    Tolerant of short/odd strings: undecodable pairs become 0.
    """
    s = (hex_str or "").strip()
    out: list[int] = []
    for i in range(0, min(len(s), MAX_SCENE * 2), 2):
        pair = s[i : i + 2]
        try:
            out.append(int(pair, 16))
        except ValueError:
            out.append(0)
    return out


@dataclass(frozen=True)
class SceneCatalog:
    """Lookup of (room, scene) -> {channel: level}. Scene numbers are 1..16."""

    _levels: dict[tuple[int, int], dict[int, int]] = field(default_factory=dict)
    _room_channels: dict[int, set[int]] = field(default_factory=dict)

    def levels_for(self, room: int, scene: int) -> dict[int, int] | None:
        """Channel->level map for a fired scene, or None if unknown.

        Scene 0 is synthesised as "every known channel in the room -> 0" (OFF).
        """
        if scene == 0:
            channels = self._room_channels.get(room)
            if not channels:
                return None
            return {ch: 0 for ch in channels}
        return self._levels.get((room, scene))

    def rooms(self) -> set[int]:
        return set(self._room_channels)

    @property
    def is_empty(self) -> bool:
        return not self._room_channels

    @property
    def entry_count(self) -> int:
        return len(self._levels)


def parse_rako_xml(xml_text: str) -> SceneCatalog:
    """Parse a bridge rako.xml document into a SceneCatalog."""
    levels: dict[tuple[int, int], dict[int, int]] = {}
    room_channels: dict[int, set[int]] = {}
    root = ET.fromstring(xml_text)
    for room_el in root.iter("Room"):
        rid = room_el.get("id")
        if rid is None:
            continue
        try:
            room = int(rid)
        except ValueError:
            continue
        for ch_el in room_el.findall("Channel"):
            cid = ch_el.get("id")
            if cid is None:
                continue
            try:
                channel = int(cid)
            except ValueError:
                continue
            room_channels.setdefault(room, set()).add(channel)
            lv_el = ch_el.find("Levels")
            if lv_el is None or not lv_el.text:
                continue
            for idx, level in enumerate(_parse_levels(lv_el.text)):
                levels.setdefault((room, idx + 1), {})[channel] = level
    return SceneCatalog(_levels=levels, _room_channels=room_channels)


async def fetch_scene_catalog(url: str, timeout_sec: float = 5.0) -> SceneCatalog | None:
    """Fetch and parse the bridge's rako.xml. Returns None (logged) on any failure.

    Best-effort: the caller should degrade to room-level brightness publishing if
    this returns None, never crash. A bridge that is briefly unreachable at boot
    must not take the whole bridge process down.
    """
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as resp:
            resp.raise_for_status()
            text = await resp.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("could not fetch scene catalog from %s: %s", url, exc)
        return None
    try:
        catalog = parse_rako_xml(text)
    except ET.ParseError as exc:
        log.warning("could not parse scene catalog xml from %s: %s", url, exc)
        return None
    log.info(
        "scene catalog loaded from %s: %d rooms, %d (room,scene) entries",
        url,
        len(catalog.rooms()),
        catalog.entry_count,
    )
    return catalog
