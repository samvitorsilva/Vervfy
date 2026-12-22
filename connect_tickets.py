"""Short-lived, single-use WebSocket tickets bound to a live session and Origin."""
import hashlib
import json
import secrets

from connect_protocol import _DEVICE_TYPES, _ID

_ISSUE = """
local n=redis.call('INCR',KEYS[1])
if n==1 then redis.call('EXPIRE',KEYS[1],60) end
if n>tonumber(ARGV[1]) then return 0 end
redis.call('SET',KEYS[2],ARGV[2],'EX',30,'NX')
return 1
"""
_CONSUME = """
local value=redis.call('GET',KEYS[1])
if not value then return false end
redis.call('DEL',KEYS[1])
return value
"""


class ConnectTickets:
    TTL_SECONDS = 30
    MAX_PER_MINUTE = 10

    def __init__(self, client):
        self.client = client

    @staticmethod
    def _key(ticket):
        return "vervfy:connect:v1:ticket:" + hashlib.sha256(ticket.encode()).hexdigest()

    def issue(self, identity, device_id, device_type, origin):
        if not isinstance(device_id, str) or not _ID.fullmatch(device_id):
            raise ValueError("Invalid device ID")
        if device_type not in _DEVICE_TYPES or not isinstance(origin, str):
            raise ValueError("Invalid ticket data")
        ticket = secrets.token_urlsafe(32)
        account_hash = hashlib.sha256(identity.account_id.encode()).hexdigest()
        rate_key = "vervfy:connect:v1:ticket-rate:" + account_hash
        payload = json.dumps({
            "account_id": identity.account_id,
            "session_id": identity.session_id,
            "session_version": identity.session_version,
            "device_id": device_id,
            "device_type": device_type,
            "origin": origin,
        }, separators=(",", ":"))
        issued = self.client.eval(_ISSUE, 2, rate_key, self._key(ticket), self.MAX_PER_MINUTE, payload)
        return ticket if issued else None

    def consume(self, ticket, origin):
        if not isinstance(ticket, str) or not 32 <= len(ticket) <= 128:
            return None
        raw = self.client.eval(_CONSUME, 1, self._key(ticket))
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        required = {"account_id", "session_id", "session_version", "device_id", "device_type", "origin"}
        if not isinstance(payload, dict) or set(payload) != required or payload["origin"] != origin:
            return None
        if (
            not isinstance(payload["account_id"], str) or not payload["account_id"]
            or not isinstance(payload["session_id"], str) or not payload["session_id"]
            or type(payload["session_version"]) is not int
            or not isinstance(payload["device_id"], str) or not _ID.fullmatch(payload["device_id"])
            or payload["device_type"] not in _DEVICE_TYPES
        ):
            return None
        return payload
