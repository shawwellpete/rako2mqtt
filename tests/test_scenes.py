"""Tests for the scene catalog parser (scenes.py)."""

from __future__ import annotations

from rako2mqtt.scenes import _parse_levels, parse_rako_xml

# Trimmed sample rako.xml: two example rooms, kitchen (41) + dining (45).
# Kitchen ch1 main ceiling F1/EF/E7/00 = scene1 241, scene2 239, scene3 231, scene4 off.
# Kitchen RGB-R ch3 has scene9 = 0xD8 (216), matching the room's <Scene id="9">.
SAMPLE_XML = """<rako>
  <rooms>
    <Room id="41">
      <Type>Lights</Type>
      <Title>Kitchen</Title>
      <Channel id="1">
        <Name>main ceiling lights</Name>
        <Levels>F1EFE700000000000000000000000000</Levels>
      </Channel>
      <Channel id="3">
        <Name>RGB-R</Name>
        <Levels>F1F1F10000000000D800000000000000</Levels>
      </Channel>
    </Room>
    <Room id="45">
      <Type>Lights</Type>
      <Title>Dining Room</Title>
      <Channel id="1">
        <Name>Downlights</Name>
        <Levels>F8497F3FBF0000003400000000000000</Levels>
      </Channel>
    </Room>
  </rooms>
</rako>"""


def test_parse_levels_basic() -> None:
    assert _parse_levels("F1EFE700000000000000000000000000")[:4] == [241, 239, 231, 0]


def test_parse_levels_tolerates_short_string() -> None:
    # Odd / short strings must not raise; missing pairs simply absent.
    assert _parse_levels("F1") == [241]
    assert _parse_levels("") == []


def test_catalog_levels_per_scene() -> None:
    cat = parse_rako_xml(SAMPLE_XML)
    # Scene 1: kitchen ch1=241, ch3=241
    assert cat.levels_for(41, 1) == {1: 241, 3: 241}
    # Scene 4: kitchen ceiling off, RGB-R off
    assert cat.levels_for(41, 4) == {1: 0, 3: 0}
    # Scene 9 only RGB-R carries a value (216); ceiling is 0
    assert cat.levels_for(41, 9) == {1: 0, 3: 216}


def test_catalog_dining_ramp() -> None:
    cat = parse_rako_xml(SAMPLE_XML)
    assert cat.levels_for(45, 1) == {1: 248}
    assert cat.levels_for(45, 2) == {1: 73}
    assert cat.levels_for(45, 5) == {1: 191}


def test_catalog_scene_zero_is_all_off() -> None:
    cat = parse_rako_xml(SAMPLE_XML)
    # OFF synthesised from every known channel in the room
    assert cat.levels_for(41, 0) == {1: 0, 3: 0}


def test_catalog_unknown_returns_none() -> None:
    cat = parse_rako_xml(SAMPLE_XML)
    assert cat.levels_for(99, 1) is None  # unknown room
    assert cat.levels_for(41, 1) is not None
    assert cat.rooms() == {41, 45}
    assert not cat.is_empty
