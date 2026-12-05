"""Account-scoped playback snapshots. Callers must verify track ownership."""
import json
from dataclasses import asdict

from connect_registry import ConnectRegistry
from playback_connect import PlaybackState

_WRITE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('GET', KEYS[2]) ~= ARGV[2] then return 0 end
local current = redis.call('GET', KEYS[3]) or '0'
if current ~= ARGV[3] then return 0 end
redis.call('SET', KEYS[3], ARGV[4], 'EX', 86400)
redis.call('SET', KEYS[4], ARGV[5], 'EX', 60)
return 1
"""


class ConnectState:
    def __init__(self, client):
        self.client = client

    def update(self, identity, state, expected_revision):
        if not isinstance(state, PlaybackState):
            raise ValueError("Invalid state")
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53 - 1:
            raise ValueError("Invalid revision")
        if state.revision != expected_revision + 1:
            raise ValueError("Invalid next revision")
        device, owner = ConnectRegistry._keys(identity.account_id, state.device_id)
        prefix = owner.rsplit(":", 1)[0] + ":"
        binding = ConnectRegistry._binding(identity.session_id)
        owner_value = json.dumps([state.device_id, binding], separators=(",", ":"))
        payload = json.dumps(asdict(state), separators=(",", ":"), allow_nan=False)
        return bool(self.client.eval(
            _WRITE, 4, device, owner, prefix + "revision", prefix + "state",
            binding, owner_value, str(expected_revision), str(state.revision), payload,
        ))

    def read(self, account_id):
        _, owner = ConnectRegistry._keys(account_id, "placeholder")
        prefix = owner.rsplit(":", 1)[0] + ":"
        raw = self.client.get(prefix + "state")
        return PlaybackState(**json.loads(raw)) if raw else None
