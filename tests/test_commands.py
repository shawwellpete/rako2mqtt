"""Tests for `main._commands_for_light` and `main._commands_for_channel`.

0.3.6 dropped the per-channel diff-skip from both code paths to fix a class of
cache-poisoning bugs (HA optimistic-state writes, failed-ack scene fires) that
caused real "won't turn off" symptoms. These tests reflect the new behaviour:
every targeted channel emits a command; the bridge accepts no-ops cheaply.
"""

from rako2mqtt.config import RgbwLight
from rako2mqtt.main import _commands_for_channel, _commands_for_light
from rako2mqtt.mqtt import ChannelTarget
from rako2mqtt.state import ChannelCache

KITCHEN = RgbwLight(id="kitchen_rgbw", name="Kitchen RGBW", room=41, r=3, g=4, b=5, w=6)


def _cache_with(room: int, levels: dict[int, int]) -> ChannelCache:
    cache = ChannelCache()
    for ch, lev in levels.items():
        cache.update(room, ch, lev)
    return cache


def _by_channel(commands):
    return {c.channel: c.brightness for c in commands}


def test_off_emits_all_four_channels_at_zero():
    # Light was red at 255. OFF must drive ALL four channels to 0 regardless of
    # cache state — that is the cache-poisoning fix.
    cache = _cache_with(41, {3: 255, 4: 0, 5: 0, 6: 0})
    cmds = _commands_for_light(KITCHEN, {"state": "OFF"}, cache)
    assert _by_channel(cmds) == {3: 0, 4: 0, 5: 0, 6: 0}


def test_off_with_empty_cache_still_emits_all_four():
    # Pre-0.3.6 this would return [] because every channel "already at 0".
    # That was the bug: the cache lies, so off must always reach the bridge.
    cmds = _commands_for_light(KITCHEN, {"state": "OFF"}, ChannelCache())
    assert _by_channel(cmds) == {3: 0, 4: 0, 5: 0, 6: 0}


def test_full_red_with_color():
    cmds = _commands_for_light(
        KITCHEN,
        {"state": "ON", "color": {"r": 255, "g": 0, "b": 0, "w": 0}, "brightness": 255},
        ChannelCache(),
    )
    by_ch = _by_channel(cmds)
    # All four channels emitted (no diff-skip); ch3=255 leads, others at 0.
    assert by_ch == {3: 255, 4: 0, 5: 0, 6: 0}
    # Sort puts ch3 first (highest brightness).
    assert cmds[0].channel == 3


def test_brightness_only_rescales_existing_colour_emits_all_four():
    # Light was on at full red (ch3=255). Brightness slider 128 with no color key
    # → expect ch3=128, others 0; all four emitted.
    cache = _cache_with(41, {3: 255, 4: 0, 5: 0, 6: 0})
    cmds = _commands_for_light(KITCHEN, {"state": "ON", "brightness": 128}, cache)
    assert _by_channel(cmds) == {3: 128, 4: 0, 5: 0, 6: 0}


def test_brightness_only_preserves_colour_ratio():
    # Light was amber (R=200, G=100). Brightness 100 (halve the peak) → R=100, G=50,
    # B/W=0. All four emitted.
    cache = _cache_with(41, {3: 200, 4: 100, 5: 0, 6: 0})
    cmds = _commands_for_light(KITCHEN, {"state": "ON", "brightness": 100}, cache)
    assert _by_channel(cmds) == {3: 100, 4: 50, 5: 0, 6: 0}


def test_brightness_only_when_off_defaults_to_white():
    # Light was off (empty cache). Brightness 128 no colour → white at 128.
    cmds = _commands_for_light(KITCHEN, {"state": "ON", "brightness": 128}, ChannelCache())
    assert _by_channel(cmds) == {3: 0, 4: 0, 5: 0, 6: 128}


def test_bare_state_on_with_cache_restores_last_colour():
    # Cache says green at 200. Bare {state: ON} re-asserts that colour at brightness=peak.
    # Pre-0.3.6 this returned [] (diff-skip); post-0.3.6 it emits all four (correctness
    # over throughput: the cache cannot be trusted as "already there").
    cache = _cache_with(41, {3: 0, 4: 200, 5: 0, 6: 0})
    cmds = _commands_for_light(KITCHEN, {"state": "ON"}, cache)
    assert _by_channel(cmds) == {3: 0, 4: 200, 5: 0, 6: 0}


def test_bare_state_on_no_cache_lights_white():
    # No cache (None) and bare state ON → white at full brightness, ch6=255.
    cmds = _commands_for_light(KITCHEN, {"state": "ON"}, None)
    by_ch = _by_channel(cmds)
    assert by_ch[6] == 255


def test_brightness_zero_acts_like_off():
    # Light is on at red full. Brightness=0 with no colour → drive everything to 0.
    cache = _cache_with(41, {3: 255, 4: 0, 5: 0, 6: 0})
    cmds = _commands_for_light(KITCHEN, {"state": "ON", "brightness": 0}, cache)
    assert _by_channel(cmds) == {3: 0, 4: 0, 5: 0, 6: 0}


def test_colour_change_with_brightness_overrides_peak():
    # Pure blue at brightness 100: B=100, R/G/W=0. All four emitted.
    cache = _cache_with(41, {3: 0, 4: 0, 5: 0, 6: 0})
    cmds = _commands_for_light(
        KITCHEN,
        {"state": "ON", "color": {"r": 0, "g": 0, "b": 255, "w": 0}, "brightness": 100},
        cache,
    )
    assert _by_channel(cmds) == {3: 0, 4: 0, 5: 100, 6: 0}


# ---------------------------------------------------------------------------
# _commands_for_channel — non-RGBW per-channel topic (e.g. light.kitchen_hob).
# 0.3.6 dropped the diff-skip entirely; cache parameter removed from signature.
# ---------------------------------------------------------------------------


def test_per_channel_always_sends_even_when_cache_would_match():
    # The 0.3.6 fix: even when an external observer (test or cache) thinks
    # the channel is already at the target level, the command MUST reach the
    # bridge — the cache lies about physical state.
    cmds = _commands_for_channel(
        ChannelTarget(room=49, channel=3), {"state": "ON", "brightness": 255}
    )
    assert len(cmds) == 1
    assert cmds[0].room == 49
    assert cmds[0].channel == 3
    assert cmds[0].brightness == 255


def test_per_channel_off_always_fires():
    # Regression test for the reported symptom: "RGBW won't turn off via
    # entity / colour-wheel; only the Rako channel-0 switch works". OFF must
    # always reach the bridge regardless of cached state.
    cmds = _commands_for_channel(
        ChannelTarget(room=49, channel=3), {"state": "OFF", "brightness": 0}
    )
    assert len(cmds) == 1
    assert cmds[0].brightness == 0


def test_per_channel_brightness_zero_from_off_payload():
    # decode_set_payload fills brightness=0 for {state: OFF}. Verify it reaches
    # the bridge as channel=N brightness=0.
    cmds = _commands_for_channel(
        ChannelTarget(room=12, channel=2), {"state": "OFF", "brightness": 0}
    )
    assert _by_channel(cmds) == {2: 0}


def test_per_channel_mid_brightness_passes_through():
    cmds = _commands_for_channel(
        ChannelTarget(room=12, channel=2), {"state": "ON", "brightness": 128}
    )
    assert _by_channel(cmds) == {2: 128}


def test_per_channel_takes_no_cache_argument():
    # Belt-and-braces signature test — the cache parameter was removed in 0.3.6
    # because it was unused after the diff-skip dropped. Calling with cache as
    # a keyword arg must raise.
    import pytest

    with pytest.raises(TypeError):
        _commands_for_channel(
            ChannelTarget(room=49, channel=3),
            {"state": "ON", "brightness": 255},
            cache=ChannelCache(),
        )
