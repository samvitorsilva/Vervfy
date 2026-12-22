"""Internal Connect registry; callers must supply verified account and session IDs."""
import hashlib
import json
import re
import time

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

    @classmethod
    def _prefix(cls, account_id, device_id="placeholder"):
        _, owner = cls._keys(account_id, device_id)
        return owner.rsplit(":", 1)[0] + ":"

    def register(self, account_id, session_id, device_id, device_type="computer"):
        if device_type not in {"phone", "tablet", "computer"}:
            raise ValueError("Invalid device type")
        key, _ = self._keys(account_id, device_id)
        binding = self._binding(session_id)
        return bool(self.redis.eval(
            "local v=redis.call('GET',KEYS[1]); "
            "if v and v~=ARGV[1] and redis.call('EXISTS',KEYS[3])==1 then return 0 end; "
            "redis.call('SET',KEYS[1],ARGV[1],'EX',60); "
            "redis.call('SET',KEYS[2],ARGV[2],'EX',60); "
            "local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000); "
            "redis.call('ZADD',KEYS[4],now+60000,ARGV[3]); "
            "redis.call('PEXPIRE',KEYS[4],120000); return 1",
            4, key, self._prefix(account_id, device_id) + "meta:" + device_id,
            self._prefix(account_id, device_id) + "socket:" + device_id,
            self._prefix(account_id, device_id) + "device-index",
            binding, device_type, device_id,
        ))

    def acquire_connection(self, account_id, session_id, device_id, connection_id):
        key, _ = self._keys(account_id, device_id)
        if not isinstance(connection_id, str) or not _ID.fullmatch(connection_id):
            raise ValueError("Invalid connection ID")
        lease = self._prefix(account_id, device_id) + "socket:" + device_id
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "if redis.call('SET',KEYS[2],ARGV[2],'EX',60,'NX') then return 1 end; return 0",
            2, key, lease, self._binding(session_id), connection_id,
        ))

    def renew_connection(self, account_id, session_id, device_id, connection_id):
        key, _ = self._keys(account_id, device_id)
        prefix = self._prefix(account_id, device_id)
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "if redis.call('GET',KEYS[2])~=ARGV[2] then return 0 end; "
            "redis.call('EXPIRE',KEYS[1],60); redis.call('EXPIRE',KEYS[2],60); "
            "redis.call('EXPIRE',KEYS[3],60); "
            "local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000); "
            "redis.call('ZADD',KEYS[4],now+60000,ARGV[3]); "
            "redis.call('PEXPIRE',KEYS[4],120000); return 1",
            4, key, prefix + "socket:" + device_id, prefix + "meta:" + device_id,
            prefix + "device-index", self._binding(session_id), connection_id, device_id,
        ))

    def release_connection(self, account_id, device_id, connection_id):
        self._keys(account_id, device_id)
        lease = self._prefix(account_id, device_id) + "socket:" + device_id
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; return redis.call('DEL',KEYS[1])",
            1, lease, connection_id,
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

    def disconnect(self, account_id, session_id, device_id, connection_id=None):
        key, owner = self._keys(account_id, device_id)
        prefix = self._prefix(account_id, device_id)
        binding = self._binding(session_id)
        identity = json.dumps([device_id, binding], separators=(",", ":"))
        return bool(self.redis.eval(
            "if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end; "
            "local socket=redis.call('GET',KEYS[4]); "
            "if socket and (ARGV[3]=='' or socket~=ARGV[3]) then return 0 end; "
            "if redis.call('GET',KEYS[2])==ARGV[2] then "
            "redis.call('DEL',KEYS[2]) end; "
            "redis.call('DEL',KEYS[1]); redis.call('DEL',KEYS[3]); "
            "if ARGV[3]~='' then redis.call('DEL',KEYS[4]) end; "
            "redis.call('ZREM',KEYS[5],ARGV[4]); return 1",
            5, key, owner, prefix + "meta:" + device_id,
            prefix + "socket:" + device_id, prefix + "device-index",
            binding, identity, connection_id or "", device_id,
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
        """Return a bounded page of currently registered devices."""
        _, owner = self._keys(account_id, "placeholder")
        prefix = self._prefix(account_id)
        index = prefix + "device-index"
        now_ms = int(time.time() * 1000)
        self.redis.zremrangebyscore(index, "-inf", now_ms)
        device_ids = self.redis.zrangebyscore(index, now_ms + 1, "+inf", start=0, num=50)
        active = self.redis.get(owner)
        if isinstance(active, bytes):
            active = active.decode("utf-8")
        devices = []
        for raw in device_ids:
            device = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if not _ID.fullmatch(device):
                continue
            name = prefix + "device:" + device
            binding = self.redis.get(name)
            if not binding:
                self.redis.zrem(index, device)
                continue
            if isinstance(binding, bytes):
                binding = binding.decode("utf-8")
            identity = json.dumps([device, binding], separators=(",", ":"))
            kind = self.redis.get(prefix + "meta:" + device) or "computer"
            if isinstance(kind, bytes):
                kind = kind.decode("utf-8", "ignore")
            if kind not in {"phone", "tablet", "computer"}:
                kind = "computer"
            devices.append({
                "device_id": device, "device_type": kind,
                "connected": bool(self.redis.get(prefix + "socket:" + device)),
                "active": identity == active,
            })
        return {"cursor": 0, "devices": devices}
