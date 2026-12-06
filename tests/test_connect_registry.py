from unittest.mock import Mock

import pytest

from connect_registry import ConnectRegistry


def test_account_keys_are_isolated():
    assert set(ConnectRegistry._keys("account-a", "device")).isdisjoint(
        ConnectRegistry._keys("account-b", "device")
    )


def test_session_binding_is_not_raw_session_id():
    assert ConnectRegistry._binding("session-a") != "session-a"
    assert ConnectRegistry._binding("session-a") != ConnectRegistry._binding("session-b")


@pytest.mark.parametrize("device", ["", "*", "../device", "a:b", "x" * 129, None])
def test_invalid_device_rejected_before_redis(device):
    client = Mock()
    with pytest.raises(ValueError):
        ConnectRegistry(client).register("account", "session", device)
    assert not client.mock_calls


@pytest.mark.parametrize("method", ["register", "claim", "heartbeat", "release", "disconnect"])
def test_registry_propagates_redis_failure(method):
    client = Mock()
    client.eval.side_effect = ConnectionError("unavailable")
    with pytest.raises(ConnectionError):
        getattr(ConnectRegistry(client), method)("account", "session", "device")


def test_discovery_does_not_return_session_binding():
    client = Mock()
    registry = ConnectRegistry(client)
    _, owner = registry._keys("account", "device")
    client.zrangebyscore.return_value = [b"device"]
    def get(name):
        if name == owner or ":socket:" in name:
            return None
        if ":meta:" in name:
            return b"computer"
        return b"session-binding"
    client.get.side_effect = get
    assert registry.discover("account") == {
        "cursor": 0, "devices": [{"device_id": "device", "device_type": "computer", "connected": False, "active": False}]
    }
    client.scan.assert_not_called()
