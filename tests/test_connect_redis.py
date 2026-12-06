"""Redis-backed atomicity, replay, and lease tests for Connect."""
import logging
import socket
import subprocess
import threading
import time

import pytest
import redis
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.websockets import WebSocketDisconnect

from connect_commands import admit
from connect_gateway import SUBPROTOCOL, build_router
from connect_limits import ConnectionBudget
from connect_registry import ConnectRegistry
from connect_security import ConnectIdentity
from connect_state import ConnectState
from connect_tickets import ConnectTickets
from playback_connect import PlaybackState


@pytest.fixture(scope="module")
def redis_client(tmp_path_factory):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen([
        "redis-server", "--port", str(port), "--bind", "127.0.0.1",
        "--save", "", "--appendonly", "no", "--dir", str(tmp_path_factory.mktemp("connect-redis")),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
    for _ in range(100):
        try:
            client.ping()
            break
        except redis.ConnectionError:
            time.sleep(0.02)
    else:
        process.terminate()
        raise RuntimeError("Redis did not start")
    yield client
    client.close()
    process.terminate()
    process.wait(timeout=5)


def test_single_use_ticket_origin_and_issue_rate(redis_client):
    redis_client.flushdb()
    tickets = ConnectTickets(redis_client)
    identity = ConnectIdentity("acct", "session", 1)
    ticket = tickets.issue(identity, "phone-1", "phone", "https://app.example")
    assert ticket
    assert tickets.consume(ticket, "https://evil.example") is None
    assert tickets.consume(ticket, "https://app.example") is None
    ticket = tickets.issue(identity, "phone-1", "phone", "https://app.example")
    assert tickets.consume(ticket, "https://app.example")["device_id"] == "phone-1"
    assert tickets.consume(ticket, "https://app.example") is None
    for index in range(8):
        assert tickets.issue(identity, f"phone-{index}", "phone", "https://app.example")
    assert tickets.issue(identity, "phone-last", "phone", "https://app.example") is None


def test_socket_leases_discovery_and_connection_budgets(redis_client):
    redis_client.flushdb()
    registry = ConnectRegistry(redis_client)
    assert registry.register("acct", "session", "laptop", "computer")
    assert registry.acquire_connection("acct", "session", "laptop", "socket-a")
    assert not registry.acquire_connection("acct", "session", "laptop", "socket-b")
    page = registry.discover("acct")
    assert page["devices"] == [{
        "device_id": "laptop", "device_type": "computer", "connected": True, "active": False,
    }]
    budget = ConnectionBudget(redis_client, limit=2, total_limit=3)
    tokens = [budget.acquire("acct") for _ in range(3)]
    assert tokens[0] and tokens[1] and tokens[2] is None
    assert budget.renew("acct", tokens[0])
    assert budget.release("acct", tokens[0])
    assert registry.release_connection("acct", "laptop", "socket-a")


def test_stale_connection_cleanup_cannot_remove_reconnected_device(redis_client):
    redis_client.flushdb()
    registry = ConnectRegistry(redis_client)
    assert registry.register("acct", "session", "tablet", "tablet")
    assert registry.acquire_connection("acct", "session", "tablet", "socket-new")
    assert not registry.disconnect("acct", "session", "tablet", "socket-stale")
    socket_key = registry._prefix("acct", "tablet") + "socket:tablet"
    device_key, _ = registry._keys("acct", "tablet")
    assert redis_client.get(socket_key) == "socket-new"
    assert redis_client.get(device_key) == registry._binding("session")
    assert registry.disconnect("acct", "session", "tablet", "socket-new")
    assert redis_client.get(socket_key) is None
    assert redis_client.get(device_key) is None


def test_owner_claim_is_atomic_and_state_updates_are_bound(redis_client):
    redis_client.flushdb()
    ids = [ConnectIdentity("acct", "session-a", 1), ConnectIdentity("acct", "session-b", 1)]
    names = ["device-a", "device-b"]
    sockets = ["socket-a", "socket-b"]
    registry, states = ConnectRegistry(redis_client), ConnectState(redis_client)
    for identity, name, token in zip(ids, names, sockets):
        assert registry.register("acct", identity.session_id, name, "computer")
        assert registry.acquire_connection("acct", identity.session_id, name, token)
    barrier, results = threading.Barrier(2), []

    def claim(identity, name, token):
        barrier.wait()
        results.append(states.claim(identity, PlaybackState(name, "track-1", 0, True, 1), 0,
                                    "claim-" + name, connection_id=token))

    threads = [threading.Thread(target=claim, args=(i, n, s)) for i, n, s in zip(ids, names, sockets)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(timeout=5)
    assert sum(bool(value) for value in results) == 1
    owner = states.owner("acct")
    index = names.index(owner)
    owner_identity, owner_socket = ids[index], sockets[index]
    assert states.read("acct").revision == 1
    assert states.update(ids[index], PlaybackState(owner, "track-1", 3.5, True, 2), 1,
                         connection_id=sockets[index])
    assert states.read("acct").position_seconds == 3.5
    assert not states.update(ids[1 - index], PlaybackState(owner, "track-1", 4, True, 3), 2,
                             connection_id=sockets[1 - index])
    assert registry.disconnect("acct", owner_identity.session_id, owner, owner_socket)
    assert states.owner("acct") is None
    assert states.read("acct").revision == 2
    new_identity = ConnectIdentity("acct", "session-new", 1)
    assert registry.register("acct", "session-new", "device-new", "phone")
    assert registry.acquire_connection("acct", "session-new", "device-new", "socket-new")
    assert states.claim(new_identity, PlaybackState("device-new", "track-1", 8, True, 3), 2,
                        "claim-after-disconnect", connection_id="socket-new")


def test_command_replay_and_transfer(redis_client):
    redis_client.flushdb()
    registry, states = ConnectRegistry(redis_client), ConnectState(redis_client)
    sender, target = ConnectIdentity("acct", "sender", 1), ConnectIdentity("acct", "target", 1)
    registry.register("acct", "sender", "laptop", "computer")
    registry.acquire_connection("acct", "sender", "laptop", "socket-l")
    registry.register("acct", "target", "phone", "phone")
    registry.acquire_connection("acct", "target", "phone", "socket-p")
    assert states.claim(sender, PlaybackState("laptop", "track-1", 20, True, 1), 0,
                        "claim-1", connection_id="socket-l")
    channel = "vervfy:connect:test-events"
    pause = '{"action":"pause","request_id":"pause-1","revision":1,"target_device_id":"laptop"}'
    assert admit(redis_client, target, "phone", pause, channel=channel, connection_id="socket-p")
    assert not admit(redis_client, target, "phone", pause, channel=channel, connection_id="socket-p")
    transfer = '{"action":"transfer","request_id":"transfer-1","revision":1,"new_device_id":"phone"}'
    assert admit(redis_client, sender, "laptop", transfer, channel=channel, connection_id="socket-l")
    assert states.owner("acct") == "phone"
    assert states.read("acct").revision == 2
    assert not admit(redis_client, sender, "laptop", transfer, channel=channel, connection_id="socket-l")


@pytest.mark.parametrize(("repeat", "expected_repeat"), [(None, "off"), ("all", "all")])
def test_authenticated_gateway_ticket_and_live_socket(redis_client, repeat, expected_repeat, caplog):
    redis_client.flushdb()
    caplog.set_level(logging.INFO, logger="vervfy.connect")

    class Users:
        def get_by_id(self, user_id):
            return {"session_version": 1} if user_id == "acct" else None

    class Sessions:
        def is_valid(self, session_id, user_id):
            return session_id == "browser-session" and user_id == "acct"

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="connect-test-secret")

    @app.get("/seed")
    def seed(request: Request):
        request.session.update({"user_id": "acct", "sid": "browser-session", "sv": 1})
        return {"ok": True}

    def require_user(request: Request):
        return {"id": request.session.get("user_id")}

    def require_csrf():
        return None

    app.include_router(build_router(
        enabled=True, allowed_origins={"https://app.example"},
        websocket_url="wss://api.example/api/connect/ws", user_store=Users(),
        session_store=Sessions(), redis_client=redis_client, require_user=require_user,
        require_csrf=require_csrf, track_exists=lambda _account, _track: True,
    ))
    client = TestClient(app)
    client.get("/seed")
    body = {"device_id": "laptop", "device_type": "computer"}
    denied = client.post("/api/connect/ticket", json=body, headers={"Origin": "https://attacker.example"})
    assert denied.status_code == 403
    issued = client.post("/api/connect/ticket", json=body, headers={"Origin": "https://app.example"})
    assert issued.status_code == 200
    ticket = issued.json()["ticket"]
    with client.websocket_connect(
        "/api/connect/ws", subprotocols=[SUBPROTOCOL, ticket], headers={"origin": "https://app.example"}
    ) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "hello" and hello["device_id"] == "laptop"
        claim = {
            "type": "claim", "request_id": "claim-once", "revision": 1,
            "track_id": "track-1", "position_seconds": 5, "playing": True,
        }
        if repeat is not None:
            claim["repeat"] = repeat
        websocket.send_json(claim)
        replies = [websocket.receive_json() for _ in range(3)]
        assert any(reply.get("type") == "claim_ack" and reply.get("revision") == 1 for reply in replies)
    assert "Connect playback claim accepted" in caplog.text
    assert "track-1" not in caplog.text
    assert "laptop" not in caplog.text
    assert ConnectState(redis_client).owner("acct") == "laptop"
    assert ConnectState(redis_client).read("acct").repeat == expected_repeat
    tablet = client.post(
        "/api/connect/ticket",
        json={"device_id": "tablet", "device_type": "computer"},
        headers={"Origin": "https://app.example"},
    ).json()["ticket"]
    with client.websocket_connect(
        "/api/connect/ws", subprotocols=[SUBPROTOCOL, tablet], headers={"origin": "https://app.example"}
    ) as websocket:
        tablet_hello = websocket.receive_json()
        assert tablet_hello["owner_device_id"] == "laptop"
        assert tablet_hello["state"]["track_id"] == "track-1"
        assert tablet_hello["state"]["position_seconds"] == 5
        assert tablet_hello["state"]["playing"] is True
        assert tablet_hello["state"]["repeat"] == expected_repeat
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/api/connect/ws", subprotocols=[SUBPROTOCOL, ticket], headers={"origin": "https://app.example"}
        ):
            pass
