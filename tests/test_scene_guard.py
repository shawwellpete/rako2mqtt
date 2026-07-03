"""SceneEchoGuard: suppress the bridge's echo of scenes we fired (0.4.4).

Production evidence (2026-07-03 logs): every HA-originated scene fire was
synced twice — once from the inbound handler, once 0-2s later when the bridge
broadcast the SET_SCENE back. The guard consumes that echo exactly once.
"""

from rako2mqtt.state import SceneEchoGuard


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_suppresses_recorded_scene_once():
    clock = _Clock()
    guard = SceneEchoGuard(window_sec=3.0, clock=clock)
    guard.record(49, 3)
    clock.now += 1.0
    assert guard.suppress(49, 3) is True
    # Consumed: a second SET_SCENE for the same room/scene is a genuine
    # wall-plate press and must pass through.
    assert guard.suppress(49, 3) is False


def test_expired_entry_is_not_suppressed():
    clock = _Clock()
    guard = SceneEchoGuard(window_sec=3.0, clock=clock)
    guard.record(49, 3)
    clock.now += 5.0
    assert guard.suppress(49, 3) is False


def test_different_room_or_scene_not_suppressed():
    guard = SceneEchoGuard(window_sec=3.0, clock=_Clock())
    guard.record(49, 3)
    assert guard.suppress(49, 2) is False
    assert guard.suppress(61, 3) is False
    # The recorded entry is still intact for its own echo.
    assert guard.suppress(49, 3) is True


def test_scene_zero_off_is_tracked():
    # Room-off (scene 0) fires echo back as an OFF/SET_SCENE-0 frame too.
    guard = SceneEchoGuard(window_sec=3.0, clock=_Clock())
    guard.record(41, 0)
    assert guard.suppress(41, 0) is True


def test_stale_entries_pruned_on_record():
    clock = _Clock()
    guard = SceneEchoGuard(window_sec=3.0, clock=clock)
    guard.record(49, 3)
    clock.now += 10.0
    guard.record(61, 1)  # prune happens here
    assert guard.suppress(49, 3) is False
    assert guard.suppress(61, 1) is True
