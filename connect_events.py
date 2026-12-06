"""Bounded account-scoped Pub/Sub for Connect events."""
import hashlib
import json

from connect_protocol import MAX_MESSAGE_BYTES


class ConnectEvents:
    def __init__(self, client):
        self.client = client

    @staticmethod
    def channel(account):
        return "vervfy:connect:v1:events:" + hashlib.sha256(account.encode()).hexdigest()

    def publish(self, account, message):
        payload = json.dumps(message, separators=(",", ":"), allow_nan=False)
        if len(payload.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Invalid event size")
        return self.client.publish(self.channel(account), payload)

    def subscribe(self, account):
        subscription = self.client.pubsub(ignore_subscribe_messages=True)
        try:
            subscription.subscribe(self.channel(account))
        except Exception:
            subscription.close()
            raise
        return subscription
