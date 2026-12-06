"""Strict, bounded messages accepted by Vervfy Connect."""
import json
import math
import re

MAX_MESSAGE_BYTES = 4096
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACTIONS = frozenset({"play", "pause", "next", "previous", "seek", "repeat", "shuffle", "transfer"})
_DEVICE_TYPES = frozenset({"phone", "tablet", "computer"})


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def _loads(raw):
    try:
        return json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid message") from exc


def decode_command(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    data = _loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid command")
    action = data.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("Unsupported action")
    target_field = "new_device_id" if action == "transfer" else "target_device_id"
    expected = {"action", "request_id", "revision", target_field}
    if action == "seek":
        expected.add("position_seconds")
    if action == "repeat":
        expected.add("repeat")
    if action == "shuffle":
        expected.add("shuffle")
    if set(data) != expected:
        raise ValueError("Invalid command fields")
    if not isinstance(data["request_id"], str) or not _ID.fullmatch(data["request_id"]):
        raise ValueError("Invalid request ID")
    if type(data["revision"]) is not int or not 0 <= data["revision"] <= 2**53 - 1:
        raise ValueError("Invalid revision")
    if not isinstance(data[target_field], str) or not _ID.fullmatch(data[target_field]):
        raise ValueError("Invalid target device")
    if action == "seek":
        position = data["position_seconds"]
        if type(position) not in (int, float) or not 0 <= position <= 604800 or not math.isfinite(position):
            raise ValueError("Invalid seek position")
    if action == "repeat" and data["repeat"] not in ("off", "all", "one"):
        raise ValueError("Invalid repeat mode")
    if action == "shuffle" and type(data["shuffle"]) is not bool:
        raise ValueError("Invalid shuffle mode")
    return data


def decode_device(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    data = _loads(raw)
    if not isinstance(data, dict) or set(data) != {"device_id", "device_type"}:
        raise ValueError("Invalid device fields")
    if not isinstance(data["device_id"], str) or not _ID.fullmatch(data["device_id"]):
        raise ValueError("Invalid device ID")
    if data["device_type"] not in _DEVICE_TYPES:
        raise ValueError("Invalid device type")
    return data


def decode_state(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    data = _loads(raw)
    expected = {"type", "track_id", "position_seconds", "playing", "revision"}
    if not isinstance(data, dict) or frozenset(data) not in {frozenset(expected), frozenset(expected | {"repeat"}), frozenset(expected | {"shuffle"}), frozenset(expected | {"repeat", "shuffle"})} or data["type"] != "state":
        raise ValueError("Invalid playback state fields")
    data.setdefault("repeat", "off")
    data.setdefault("shuffle", False)
    if not isinstance(data["track_id"], str) or not 1 <= len(data["track_id"]) <= 256:
        raise ValueError("Invalid track ID")
    position = data["position_seconds"]
    if type(position) not in (int, float) or not math.isfinite(position) or not 0 <= position <= 604800:
        raise ValueError("Invalid playback position")
    if type(data["playing"]) is not bool:
        raise ValueError("Invalid playback status")
    if data["repeat"] not in ("off", "all", "one"):
        raise ValueError("Invalid repeat mode")
    if type(data["shuffle"]) is not bool:
        raise ValueError("Invalid shuffle mode")
    if type(data["revision"]) is not int or not 0 <= data["revision"] <= 2**53 - 1:
        raise ValueError("Invalid revision")
    return data
