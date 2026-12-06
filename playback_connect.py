"""Playback coordination primitives. Not exposed through application routes."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class PlaybackState:
    device_id: str
    track_id: str
    position_seconds: float
    playing: bool
    revision: int
    repeat: str = "off"
    shuffle: bool = False

    def __post_init__(self):
        for value in (self.device_id, self.track_id):
            if not isinstance(value, str) or not value or len(value) > 256:
                raise ValueError("Invalid identifier")
        if type(self.position_seconds) not in (int, float):
            raise ValueError("Invalid position")
        if not isfinite(self.position_seconds) or self.position_seconds < 0:
            raise ValueError("Invalid position")
        if type(self.playing) is not bool:
            raise ValueError("Invalid playback status")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("Invalid revision")
        if not isinstance(self.repeat, str) or self.repeat not in ("off", "all", "one"):
            raise ValueError("Invalid repeat mode")
        if type(self.shuffle) is not bool:
            raise ValueError("Invalid shuffle mode")
