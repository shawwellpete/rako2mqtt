"""Tests for the channel cache, composite recomposition, and brightness scaling."""

import asyncio

import pytest

from rako2mqtt.config import BridgeConfig, MqttConfig, RgbwLight, Settings
from rako2mqtt.state import ChannelCache, CompositeDebouncer, CompositeState, split_rgbw_command

KITCHEN = RgbwLight(id="kitchen_rgbw", name="Kitchen RGBW", room=41, r=3, g=4, b=5, w=6)
PANTRY = RgbwLight(id="hall_pantry_rgbw", name="Hall Pantry RGBW", room=61, r=7, g=8, b=9, w=10)


def _settings() -> Settings:
    return Settings(
        bridge=BridgeConfig(host="192.168.1.106"),
        mqtt=MqttConfig(host="mosquitto"),
        lights=[KITCHEN, PANTRY],
    )


def test_cache_returns_zero_for_unknown_channel():
    cache = ChannelCache()
    assert cache.get(41, 3) == 0


def test_cache_updates_and_returns_value():
    cache = ChannelCache()
    cache.update(41, 3, 200)
    assert cache.get(41, 3) == 200


def test_cache_clamps_brightness_to_byte_range():
    cache = ChannelCache()
    cache.update(41, 3, 999)
    cache.update(41, 4, -5)
    assert cache.get(41, 3) == 255
    assert cache.get(41, 4) == 0


def test_cache_invalidate_room_drops_only_that_room():
    cache = ChannelCache()
    cache.update(41, 1, 100)
    cache.update(41, 2, 200)
    cache.update(61, 1, 50)
    cache.invalidate_room(41)
    # Kitchen (room 41) entries dropped — get() returns default 0.
    assert cache.get(41, 1) == 0
    assert cache.get(41, 2) == 0
    # Lower hallway (room 61) untouched.
    assert cache.get(61, 1) == 50


def test_cache_invalidate_room_with_no_entries_is_noop():
    cache = ChannelCache()
    cache.update(41, 1, 100)
    cache.invalidate_room(99)
    assert cache.get(41, 1) == 100


def test_cache_composite_for_off():
    cache = ChannelCache()
    state = cache.composite_for(KITCHEN)
    assert state == CompositeState(state="OFF", brightness=0, rgbw=(0, 0, 0, 0))


def test_cache_composite_for_partial_red():
    cache = ChannelCache()
    cache.update(41, 3, 255)
    state = cache.composite_for(KITCHEN)
    assert state.state == "ON"
    assert state.brightness == 255
    assert state.rgbw == (255, 0, 0, 0)


def test_cache_composite_for_mixed_brightness_picks_max():
    cache = ChannelCache()
    cache.update(41, 3, 128)
    cache.update(41, 4, 64)
    cache.update(41, 6, 200)
    state = cache.composite_for(KITCHEN)
    assert state.brightness == 200
    assert state.rgbw == (128, 64, 0, 200)


def test_room_61_two_fixtures_dont_collide():
    cache = ChannelCache()
    # wine store (ch 3-6) on, pantry (ch 7-10) off
    wine = RgbwLight(id="wine", name="Wine", room=61, r=3, g=4, b=5, w=6)
    cache.update(61, 3, 255)
    assert cache.composite_for(wine).brightness == 255
    assert cache.composite_for(PANTRY).brightness == 0


def test_split_rgbw_preserves_ratios():
    assert split_rgbw_command((255, 0, 0, 0), 200) == (200, 0, 0, 0)
    assert split_rgbw_command((128, 64, 0, 0), 255) == (255, 128, 0, 0)


def test_split_rgbw_off_returns_zeros():
    assert split_rgbw_command((0, 0, 0, 0), 100) == (0, 0, 0, 0)


def test_split_rgbw_white_only():
    # max channel = brightness convention preserves saturation
    assert split_rgbw_command((0, 0, 0, 128), 64) == (0, 0, 0, 64)


@pytest.mark.asyncio
async def test_debouncer_collapses_burst_to_single_publish():
    settings = _settings()
    cache = ChannelCache()
    published: list[tuple[str, CompositeState]] = []

    async def on_publish(light, state):
        published.append((light.id, state))

    debouncer = CompositeDebouncer(settings, cache, on_publish)

    # simulate a four-channel HA-driven change arriving in quick succession
    cache.update(41, 3, 255)
    await debouncer.maybe_schedule(41, 3)
    cache.update(41, 4, 128)
    await debouncer.maybe_schedule(41, 4)
    cache.update(41, 5, 64)
    await debouncer.maybe_schedule(41, 5)
    cache.update(41, 6, 32)
    await debouncer.maybe_schedule(41, 6)

    # wait past the debounce window
    await asyncio.sleep((settings.rgbw_debounce_ms + 50) / 1000.0)

    assert len(published) == 1
    light_id, state = published[0]
    assert light_id == "kitchen_rgbw"
    assert state.rgbw == (255, 128, 64, 32)
    assert state.brightness == 255


@pytest.mark.asyncio
async def test_debouncer_ignores_non_rgbw_channels():
    settings = _settings()
    cache = ChannelCache()
    published: list = []

    async def on_publish(light, state):
        published.append((light, state))

    debouncer = CompositeDebouncer(settings, cache, on_publish)
    await debouncer.maybe_schedule(41, 1)  # main ceiling, not part of rgbw fixture
    await asyncio.sleep((settings.rgbw_debounce_ms + 50) / 1000.0)
    assert published == []
