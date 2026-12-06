from dataclasses import FrozenInstanceError

import pytest

from playback_connect import PlaybackState


def test_valid_state():
    state = PlaybackState("device", "track", 12.5, True, 1)
    assert state.position_seconds == 12.5
    with pytest.raises(FrozenInstanceError):
        state.revision = 2


@pytest.mark.parametrize("position", [-1, float("nan"), float("inf"), True, "12"])
def test_invalid_position(position):
    with pytest.raises(ValueError):
        PlaybackState("device", "track", position, True, 1)


@pytest.mark.parametrize("device,track", [("", "track"), ("device", ""), (None, "track"), ("x" * 257, "track")])
def test_invalid_identifiers(device, track):
    with pytest.raises(ValueError):
        PlaybackState(device, track, 0, False, 0)


@pytest.mark.parametrize("playing,revision", [(1, 0), (True, -1), (True, False), (True, 1.5)])
def test_invalid_status_or_revision(playing, revision):
    with pytest.raises(ValueError):
        PlaybackState("device", "track", 0, playing, revision)
