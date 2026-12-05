"""Internal Connect registry; callers must supply verified account and session IDs."""
import hashlib
import json
import re

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CLAIM = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
local owner = redis.call('GET', KEYS[2])
if owner and owner ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""


class ConnectRegistry:
    def __init__(self, redis_client):
        self.redis = redis_client

    @staticmethod
    def _keys(account_id, device_id):
        if not isinstance(device_id, str) or not _ID.fullmatch(device_id):
            raise ValueError("Invalid device ID")
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("Invalid account")
        scope = hashlib.sha256(account_id.encode()).hexdigest()
        prefix = "vervfy:connect:v1:{" + scope + "}:"
        return prefix + "device:" + device_id, prefix + "owner"

    @staticmethod
    def _binding(session_id):
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Invalid session")
        return hashlib.sha256(session_id.encode()).hexdigest()

    def register(self, account_id, session_id, device_id):
        key, _ = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        return bool(self.redis.eval(
            "local v=redis.call('GET',KEYS[1]); "
            "if v and v~=ARGV[1] then return 0 end; "
            "redis.call('SET',KEYS[1],ARGV[1],'EX',60); return 1",
            1, key, binding,
        ))

    def claim(self, account_id, session_id, device_id):
        key, owner = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        identity = json.dumps([device_id, binding], separators=(",", ":"))
        return bool(self.redis.eval(_CLAIM, 2, key, owner, binding, identity, 30))

    def heartbeat(self, account_id, session_id, device_id):
        key, owner = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        identity = json.dumps([device_id, binding], separators=(",", ":"))
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "redis.call('EXPIRE',KEYS[1],60); "
            "if redis.call('GET',KEYS[2])==ARGV[2] then "
            "redis.call('EXPIRE',KEYS[2],30) end; return 1",
            2, key, owner, binding, identity,
        ))

    def disconnect(self, account_id, session_id, device_id):
        key, owner = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        identity = json.dumps([device_id, binding], separators=(",", ":"))
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "if redis.call('GET',KEYS[2])==ARGV[2] then "
            "redis.call('DEL',KEYS[2]) end; "
            "redis.call('DEL',KEYS[1]); return 1",
            2, key, owner, binding, identity,
        ))

    def release(self, account_id, session_id, device_id):
        key, owner = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        identity = json.dumps([device_id, binding], separators=(",", ":"))
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "if redis.call('GET',KEYS[2])~=ARGV[2] then return 0 end; "
            "return redis.call('DEL',KEYS[2])",
            2, key, owner, binding, identity,
        ))

    def discover(self, account_id, *, cursor=0):
        """Return one bounded scan page; callers must verify live sessions."""
        key, owner = self._keys(account_id, "placeholder")
        prefix = key.rsplit(":", 1)[0] + ":"
        next_cursor, keys = self.redis.scan(
            cursor=cursor, match=prefix + "*", count=32,
        )
        active = self.redis.get(owner)
        if isinstance(active, bytes):
            active = active.decode("utf-8")
        devices = []
        for raw in keys:
            name = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if not name.startswith(prefix):
                continue
            device = name[len(prefix):]
            if not _ID.fullmatch(device):
                continue
            binding = self.redis.get(name)
            if not binding:
                continue
            if isinstance(binding, bytes):
                binding = binding.decode("utf-8")
            identity = json.dumps([device, binding], separators=(",", ":"))
            devices.append({"device_id": device, "active": identity == active})
        return {"cursor": next_cursor, "devices": devices}
