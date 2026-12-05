"""Bounded command decoding for the future Connect gateway."""
import json
import math
import re

MAX_MESSAGE_BYTES = 4096
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACTIONS = frozenset({"play", "pause", "next", "previous", "seek"})


def decode_command(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate field")
            result[key] = value
        return result
    try:
        data = json.loads(raw, object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid command") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid command")
    action = data.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("Unsupported action")
    expected = {"action", "request_id", "revision"}
    if action == "seek":
        expected.add("position_seconds")
    if set(data) != expected:
        raise ValueError("Invalid command fields")
    request_id = data["request_id"]
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise ValueError("Invalid request ID")
    revision = data["revision"]
    if type(revision) is not int or not 0 <= revision <= 2**53 - 1:
        raise ValueError("Invalid revision")
    if action == "seek":
        position = data["position_seconds"]
        if type(position) not in (int, float) or not 0 <= position <= 604800:
            raise ValueError("Invalid seek position")
        if not math.isfinite(position):
            raise ValueError("Invalid seek position")
    return data
