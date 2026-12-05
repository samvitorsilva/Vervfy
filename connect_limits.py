"""Distributed connection leases; no production integration."""
import hashlib
import uuid

_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD', KEYS[1], now + 45, ARGV[2])
redis.call('EXPIRE', KEYS[1], 60)
return 1
"""
_RENEW = """
local now = tonumber(redis.call('TIME')[1])
local expiry = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not expiry or tonumber(expiry) <= now then return 0 end
redis.call('ZADD', KEYS[1], now + 45, ARGV[1])
redis.call('EXPIRE', KEYS[1], 60)
return 1
"""


class ConnectionBudget:
    def __init__(self, client, limit=5):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Invalid connection limit")
        self.client = client
        self.limit = limit

    @staticmethod
    def key(account):
        if not isinstance(account, str) or not account:
            raise ValueError("Invalid account")
        return "vervfy:connect:v1:connections:" + hashlib.sha256(account.encode()).hexdigest()

    def acquire(self, account):
        token = uuid.uuid4().hex
        if self.client.eval(_ACQUIRE, 1, self.key(account), self.limit, token):
            return token
        return None

    def renew(self, account, token):
        return bool(self.client.eval(_RENEW, 1, self.key(account), token))

    def release(self, account, token):
        return bool(self.client.zrem(self.key(account), token))
