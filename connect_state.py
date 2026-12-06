"""Atomic, account-scoped playback ownership and snapshots."""
import hashlib
import json
from dataclasses import asdict

from connect_events import ConnectEvents
from connect_registry import ConnectRegistry
from playback_connect import PlaybackState

_WRITE = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
if redis.call('GET',KEYS[2])~=ARGV[2] then return 0 end
if ARGV[6]~='' and redis.call('GET',KEYS[6])~=ARGV[6] then return 0 end
local current=redis.call('GET',KEYS[3]) or '0'
if current~=ARGV[3] then return 0 end
local priorRaw=redis.call('GET',KEYS[4])
if not priorRaw then return 0 end
local prior=cjson.decode(priorRaw)
local nextState=cjson.decode(ARGV[5])
if prior.track_id~=nextState.track_id then return 0 end
local count=tonumber(redis.call('GET',KEYS[5]) or '0')
if count>=10 then return 0 end
if redis.call('INCR',KEYS[5])==1 then redis.call('EXPIRE',KEYS[5],10) end
redis.call('SET',KEYS[3],ARGV[4],'EX',86400)
redis.call('SET',KEYS[4],ARGV[5],'EX',86400)
return 1
"""

_CLAIM = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return false end
if ARGV[6]~='' and redis.call('GET',KEYS[7])~=ARGV[6] then return false end
local current=redis.call('GET',KEYS[3]) or '0'
if current~=ARGV[2] then return false end
if redis.call('EXISTS',KEYS[4])==1 then return false end
local count=tonumber(redis.call('GET',KEYS[5]) or '0')
if count>=20 then return false end
if redis.call('INCR',KEYS[5])==1 then redis.call('EXPIRE',KEYS[5],10) end
local next=tonumber(current)+1
local state=cjson.decode(ARGV[5])
state.revision=next
redis.call('SET',KEYS[2],ARGV[3],'EX',30)
redis.call('SET',KEYS[3],tostring(next),'EX',86400)
redis.call('SET',KEYS[4],'1','EX',120)
redis.call('SET',KEYS[6],cjson.encode(state),'EX',86400)
redis.call('PUBLISH',KEYS[8],cjson.encode({type='owner',owner_device_id=ARGV[4],state=state}))
return next
"""


class ConnectState:
    def __init__(self, client):
        self.client = client

    def update(self, identity, state, expected_revision, *, connection_id=""):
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
            _WRITE, 6, device, owner, prefix + "revision", prefix + "state",
            prefix + "state-budget", prefix + "socket:" + state.device_id,
            binding, owner_value, str(expected_revision), str(state.revision),
            payload, connection_id,
        ))

    def claim(self, identity, state, expected_revision, request_id, *, channel=None, connection_id=""):
        if not isinstance(state, PlaybackState):
            raise ValueError("Invalid state")
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53 - 1:
            raise ValueError("Invalid revision")
        if state.revision != expected_revision + 1:
            raise ValueError("Invalid next revision")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError("Invalid request ID")
        device, owner = ConnectRegistry._keys(identity.account_id, state.device_id)
        prefix = owner.rsplit(":", 1)[0] + ":"
        binding = ConnectRegistry._binding(identity.session_id)
        owner_value = json.dumps([state.device_id, binding], separators=(",", ":"))
        request_key = prefix + "request:" + hashlib.sha256(request_id.encode()).hexdigest()
        if channel is None:
            channel = ConnectEvents.channel(identity.account_id)
        return self.client.eval(
            _CLAIM, 8, device, owner, prefix + "revision", request_key,
            prefix + "command-budget", prefix + "state",
            prefix + "socket:" + state.device_id, channel,
            binding, str(expected_revision), owner_value, state.device_id,
            json.dumps(asdict(state), separators=(",", ":"), allow_nan=False), connection_id,
        )

    def read(self, account_id):
        _, owner = ConnectRegistry._keys(account_id, "placeholder")
        prefix = owner.rsplit(":", 1)[0] + ":"
        raw = self.client.get(prefix + "state")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        return PlaybackState(**json.loads(raw)) if raw else None

    def owner(self, account_id):
        _, owner = ConnectRegistry._keys(account_id, "placeholder")
        raw = self.client.get(owner)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            value = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None
        return value[0] if isinstance(value, list) and len(value) == 2 else None
