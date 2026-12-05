"""Internal ephemeral command transport; not yet wired to the gateway."""
import hashlib
import json

from connect_protocol import decode_command, MAX_MESSAGE_BYTES


class ConnectEvents:
    def __init__(self, client):
        self.client = client

    @staticmethod
    def channel(account):
        if not isinstance(account, str) or not account:
            raise ValueError("Invalid account")
        return "vervfy:connect:v1:events:" + hashlib.sha256(account.encode()).hexdigest()

    def publish(self, account, raw_command):
        """Caller must authorize ownership, revision and replay before publishing."""
        command = decode_command(raw_command)
        payload = json.dumps(command, separators=(",", ":"), allow_nan=False)
        if len(payload.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Invalid event size")
        return self.client.publish(self.channel(account), payload)

    def subscribe(self, account):
        """Caller owns the subscription and must close it on disconnect."""
        subscription = self.client.pubsub(ignore_subscribe_messages=True)
        try:
            subscription.subscribe(self.channel(account))
        except Exception:
            subscription.close()
            raise
        return subscription
