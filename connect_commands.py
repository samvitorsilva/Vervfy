"""Command admission only; delivery must independently verify the target."""
import hashlib

from connect_protocol import decode_command
from connect_registry import ConnectRegistry

_ADMIT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if not redis.call('GET', KEYS[2]) then return 0 end
local revision = redis.call('GET', KEYS[3])
if not revision or revision ~= ARGV[2] then return 0 end
if redis.call('EXISTS', KEYS[4]) == 1 then return 0 end
local count = tonumber(redis.call('GET', KEYS[5]) or '0')
if count >= 20 then return 0 end
if redis.call('INCR', KEYS[5]) == 1 then
    redis.call('EXPIRE', KEYS[5], 10)
end
redis.call('SET', KEYS[4], '1', 'EX', 120)
return 1
"""


def admit(client, identity, device_id, raw_command):
    """Require a live authenticated identity supplied by the gateway."""
    command = decode_command(raw_command)
    device, owner = ConnectRegistry._keys(identity.account_id, device_id)
    prefix = owner.rsplit(':', 1)[0] + ':'
    binding = ConnectRegistry._binding(identity.session_id)
    request_hash = hashlib.sha256(command['request_id'].encode()).hexdigest()
    return bool(client.eval(
        _ADMIT, 5, device, owner, prefix + 'revision',
        prefix + 'request:' + request_hash, prefix + 'command-budget',
        binding, str(command['revision']),
    ))
