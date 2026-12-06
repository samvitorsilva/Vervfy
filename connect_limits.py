"""Distributed per-account and process-wide WebSocket connection budgets."""
import hashlib
import uuid

_ACQUIRE = """
local now=tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
redis.call('ZREMRANGEBYSCORE',KEYS[2],'-inf',now)
if redis.call('ZCARD',KEYS[1])>=tonumber(ARGV[1]) or redis.call('ZCARD',KEYS[2])>=tonumber(ARGV[2]) then return 0 end
redis.call('ZADD',KEYS[1],now+45,ARGV[3]); redis.call('ZADD',KEYS[2],now+45,ARGV[3])
redis.call('EXPIRE',KEYS[1],60); redis.call('EXPIRE',KEYS[2],60); return 1
"""
_RENEW = """
local now=tonumber(redis.call('TIME')[1])
local a=redis.call('ZSCORE',KEYS[1],ARGV[1]); local g=redis.call('ZSCORE',KEYS[2],ARGV[1])
if not a or not g or tonumber(a)<=now or tonumber(g)<=now then return 0 end
redis.call('ZADD',KEYS[1],now+45,ARGV[1]); redis.call('ZADD',KEYS[2],now+45,ARGV[1])
redis.call('EXPIRE',KEYS[1],60); redis.call('EXPIRE',KEYS[2],60); return 1
"""


class ConnectionBudget:
    GLOBAL_KEY = "vervfy:connect:v1:connections:global"

    def __init__(self, client, limit=5, total_limit=50):
        if type(limit) is not int or not 1 <= limit <= 20 or type(total_limit) is not int or not 1 <= total_limit <= 1000:
            raise ValueError("Invalid connection limit")
        self.client, self.limit, self.total_limit = client, limit, total_limit

    @staticmethod
    def key(account):
        if not isinstance(account, str) or not account:
            raise ValueError("Invalid account")
        return "vervfy:connect:v1:connections:" + hashlib.sha256(account.encode()).hexdigest()

    def acquire(self, account):
        token = uuid.uuid4().hex
        if self.client.eval(_ACQUIRE, 2, self.key(account), self.GLOBAL_KEY, self.limit, self.total_limit, token):
            return token
        return None

    def renew(self, account, token):
        return bool(self.client.eval(_RENEW, 2, self.key(account), self.GLOBAL_KEY, token))

    def release(self, account, token):
        a = self.client.zrem(self.key(account), token)
        g = self.client.zrem(self.GLOBAL_KEY, token)
        return bool(a or g)
