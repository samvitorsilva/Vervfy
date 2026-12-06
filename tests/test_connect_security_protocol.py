import json
from unittest.mock import Mock

import pytest

from connect_security import validate_identity, origin_allowed
from connect_protocol import decode_command


@pytest.mark.parametrize("origin", [None, "", "null", "*", "https://vervfy.com.evil.example"])
def test_reject_origin(origin):
    assert not origin_allowed(origin, {"https://vervfy.com"})


def test_accept_exact_origin():
    assert origin_allowed("https://vervfy.com", {"https://vervfy.com"})


@pytest.mark.parametrize("version,valid,accepted", [(1, True, True), (2, True, False), (1, False, False), (True, True, False)])
def test_live_identity(version, valid, accepted):
    users = Mock()
    users.get_by_id.return_value = {"session_version": 1}
    sessions = Mock()
    sessions.is_valid.return_value = valid
    result = validate_identity({"user_id": "account", "sid": "session", "sv": version}, users, sessions)
    assert (result is not None) == accepted


@pytest.mark.parametrize("action", ["play", "pause", "next", "previous"])
def test_commands(action):
    command = {"action": action, "request_id": "req-1", "revision": 1, "target_device_id": "device"}
    assert decode_command(json.dumps(command)) == command


@pytest.mark.parametrize("position", [-1, True, float("nan"), float("inf"), 604801])
def test_invalid_seek(position):
    with pytest.raises(ValueError):
        decode_command(json.dumps({"action": "seek", "request_id": "req", "revision": 1, "target_device_id": "device", "position_seconds": position}))


@pytest.mark.parametrize("raw", ["[]", "{}", "x" * 4097, '{"action":"play","action":"pause","request_id":"req","revision":1}', '{"action":"play","request_id":"req","revision":1,"account_id":"other"}'])
def test_invalid_messages(raw):
    with pytest.raises(ValueError):
        decode_command(raw)
