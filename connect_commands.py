"""Atomic remote-control admission, replay protection, and device transfer."""
import hashlib
import json

from connect_protocol import decode_command
from connect_registry import ConnectRegistry

_ADMIT = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
if redis.call('GET',KEYS[2])~=ARGV[2] then return 0 end
local activeRaw=redis.call('GET',KEYS[3])
local targetBinding=redis.call('GET',KEYS[4])
local revision=redis.call('GET',KEYS[5])
if not activeRaw or not targetBinding or not revision or revision~=ARGV[3] then return 0 end
if not redis.call('GET',KEYS[8]) then return 0 end
if redis.call('EXISTS',KEYS[6])==1 then return 0 end
local active=cjson.decode(activeRaw)
if active[1]~=ARGV[4] or active[2]~=targetBinding then return 0 end
local count=tonumber(redis.call('GET',KEYS[7]) or '0')
if count>=20 then return 0 end
if redis.call('INCR',KEYS[7])==1 then redis.call('EXPIRE',KEYS[7],10) end
redis.call('SET',KEYS[6],'1','EX',120)
redis.call('PUBLISH',KEYS[9],ARGV[5])
return 1
"""
_TRANSFER = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return false end
if redis.call('GET',KEYS[2])~=ARGV[2] then return false end
local ownerRaw=redis.call('GET',KEYS[3])
local targetBinding=redis.call('GET',KEYS[4])
local revision=redis.call('GET',KEYS[5])
local stateRaw=redis.call('GET',KEYS[6])
if not ownerRaw or not targetBinding or not revision or revision~=ARGV[3] or not stateRaw then return false end
if not redis.call('GET',KEYS[9]) then return false end
if redis.call('EXISTS',KEYS[7])==1 then return false end
local owner=cjson.decode(ownerRaw)
local activeBinding=redis.call('GET',ARGV[4]..'device:'..owner[1])
if not activeBinding or activeBinding~=owner[2] or owner[1]==ARGV[5] then return false end
local count=tonumber(redis.call('GET',KEYS[8]) or '0')
if count>=20 then return false end
if redis.call('INCR',KEYS[8])==1 then redis.call('EXPIRE',KEYS[8],10) end
local state=cjson.decode(stateRaw)
state.device_id=ARGV[5]
state.revision=tonumber(revision)+1
redis.call('SET',KEYS[3],cjson.encode({ARGV[5],targetBinding}),'EX',30)
redis.call('SET',KEYS[5],tostring(state.revision),'EX',86400)
redis.call('SET',KEYS[6],cjson.encode(state),'EX',86400)
redis.call('SET',KEYS[7],'1','EX',120)
redis.call('PUBLISH',KEYS[10],cjson.encode({type='owner',owner_device_id=ARGV[5],state=state}))
return state.revision
"""


def admit(client, identity, device_id, raw_command, *, channel, connection_id):
    command = decode_command(raw_command)
    device, owner = ConnectRegistry._keys(identity.account_id, device_id)
    prefix = owner.rsplit(":", 1)[0] + ":"
    binding = ConnectRegistry._binding(identity.session_id)
    request_key = prefix + "request:" + hashlib.sha256(command["request_id"].encode()).hexdigest()
    if command["action"] == "transfer":
        target_id = command["new_device_id"]
        target, _ = ConnectRegistry._keys(identity.account_id, target_id)
        return bool(client.eval(
            _TRANSFER, 10, device, prefix + "socket:" + device_id, owner, target,
            prefix + "revision", prefix + "state", request_key,
            prefix + "command-budget", prefix + "socket:" + target_id, channel,
            binding, connection_id, str(command["revision"]), prefix, target_id,
        ))
    target_id = command["target_device_id"]
    target, _ = ConnectRegistry._keys(identity.account_id, target_id)
    payload = json.dumps({"type": "command", "sender_device_id": device_id, **command}, separators=(",", ":"))
    return bool(client.eval(
        _ADMIT, 9, device, prefix + "socket:" + device_id, owner, target,
        prefix + "revision", request_key, prefix + "command-budget",
        prefix + "socket:" + target_id, channel,
        binding, connection_id, str(command["revision"]), target_id, payload,
    ))
