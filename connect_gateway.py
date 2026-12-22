"""Opt-in, session-authenticated Connect APIs and bounded WebSocket gateway."""
import asyncio
import json
import logging
import uuid
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from starlette.concurrency import run_in_threadpool

from connect_commands import admit
from connect_events import ConnectEvents
from connect_limits import ConnectionBudget
from connect_protocol import MAX_MESSAGE_BYTES, _loads, decode_command, decode_device, decode_state
from connect_registry import ConnectRegistry
from connect_security import origin_allowed, validate_identity
from connect_state import ConnectState
from connect_tickets import ConnectTickets
from playback_connect import PlaybackState

log = logging.getLogger("vervfy.connect")
SUBPROTOCOL = "vervfy.connect.v1"


def _identity(session, users, sessions):
    try:
        return validate_identity(session, users, sessions)
    except Exception:
        return None


def _state(state):
    return asdict(state) if isinstance(state, PlaybackState) else None


def build_router(*, enabled, allowed_origins, websocket_url, user_store, session_store,
                 redis_client, require_user, require_csrf, track_exists):
    router = APIRouter()
    origins = frozenset(allowed_origins)
    active = bool(enabled and redis_client is not None and websocket_url)
    registry = ConnectRegistry(redis_client) if active else None
    tickets = ConnectTickets(redis_client) if active else None
    states = ConnectState(redis_client) if active else None
    events = ConnectEvents(redis_client) if active else None
    budgets = ConnectionBudget(redis_client, limit=5, total_limit=50) if active else None

    @router.get("/api/connect/config")
    async def config(response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return {"enabled": active, "websocket_url": websocket_url if active else None}

    @router.post("/api/connect/ticket")
    async def issue_ticket(request: Request, response: Response,
                           user=Depends(require_user), _csrf=Depends(require_csrf)):
        if not active:
            raise HTTPException(404, "Not found")
        origin = request.headers.get("origin")
        if not origin_allowed(origin, origins):
            raise HTTPException(403, "Connect is unavailable from this origin")
        if request.headers.get("content-length", "0").isdigit() and int(request.headers["content-length"]) > 1024:
            raise HTTPException(413, "Device registration is too large")
        try:
            raw_body = await request.body()
            if len(raw_body) > 1024:
                raise ValueError
            body = decode_device(raw_body.decode("utf-8"))
            device_id, device_type = body["device_id"], body["device_type"]
        except (UnicodeDecodeError, ValueError):
            raise HTTPException(400, "Invalid device registration") from None
        identity = await run_in_threadpool(_identity, request.session, user_store, session_store)
        if identity is None or identity.account_id != str(user["id"]):
            raise HTTPException(401, "Not authenticated")
        try:
            ticket = await run_in_threadpool(tickets.issue, identity, device_id, device_type, origin)
        except ValueError:
            raise HTTPException(400, "Invalid device registration") from None
        except Exception:
            log.warning("Connect ticket service unavailable")
            raise HTTPException(503, "Connect is temporarily unavailable") from None
        if ticket is None:
            raise HTTPException(429, "Too many Connect requests")
        response.headers["Cache-Control"] = "private, no-store"
        return {"ticket": ticket, "expires_in": tickets.TTL_SECONDS}

    @router.get("/api/connect/devices")
    async def devices(response: Response, user=Depends(require_user)):
        if not active:
            raise HTTPException(404, "Not found")
        response.headers["Cache-Control"] = "private, no-store"
        try:
            return await run_in_threadpool(registry.discover, str(user["id"]))
        except Exception:
            log.warning("Connect device lookup failed")
            raise HTTPException(503, "Connect is temporarily unavailable") from None

    @router.get("/api/connect/state")
    async def current_state(response: Response, user=Depends(require_user)):
        if not active:
            raise HTTPException(404, "Not found")
        response.headers["Cache-Control"] = "private, no-store"
        try:
            account = str(user["id"])
            owner = await run_in_threadpool(states.owner, account)
            snapshot = await run_in_threadpool(states.read, account)
            return {"owner_device_id": owner, "state": _state(snapshot)}
        except Exception:
            log.warning("Connect state lookup failed")
            raise HTTPException(503, "Connect is temporarily unavailable") from None

    @router.websocket("/api/connect/ws")
    async def websocket(socket: WebSocket):
        origin = socket.headers.get("origin")
        protocols = [value.strip() for value in socket.headers.get("sec-websocket-protocol", "").split(",")]
        ticket = next((value for value in protocols if value and value != SUBPROTOCOL), None)
        if not active or not origin_allowed(origin, origins) or SUBPROTOCOL not in protocols or not ticket:
            await socket.close(code=1008)
            return
        identity = device_id = None
        connection_id = uuid.uuid4().hex
        budget_token = None
        registered = lease = False
        subscription = None
        try:
            payload = await run_in_threadpool(tickets.consume, ticket, origin)
            if payload is None:
                await socket.close(code=1008)
                return
            identity = await run_in_threadpool(_identity, {
                "user_id": payload["account_id"], "sid": payload["session_id"],
                "sv": payload["session_version"],
            }, user_store, session_store)
            if identity is None:
                await socket.close(code=1008)
                return
            device_id = payload["device_id"]
            registered = await run_in_threadpool(
                registry.register, identity.account_id, identity.session_id, device_id, payload["device_type"]
            )
            if not registered:
                await socket.close(code=1008)
                return
            budget_token = await run_in_threadpool(budgets.acquire, identity.account_id)
            if budget_token is None:
                await run_in_threadpool(registry.disconnect, identity.account_id, identity.session_id, device_id)
                await socket.close(code=1013)
                return
            lease = await run_in_threadpool(
                registry.acquire_connection, identity.account_id, identity.session_id, device_id, connection_id
            )
            if not lease:
                await run_in_threadpool(budgets.release, identity.account_id, budget_token)
                budget_token = None
                await run_in_threadpool(registry.disconnect, identity.account_id, identity.session_id, device_id)
                registered = False
                await socket.close(code=1013)
                return
            subscription = await run_in_threadpool(events.subscribe, identity.account_id)
            owner = await run_in_threadpool(states.owner, identity.account_id)
            snapshot = await run_in_threadpool(states.read, identity.account_id)
            device_page = await run_in_threadpool(registry.discover, identity.account_id)
            await socket.accept(subprotocol=SUBPROTOCOL)
        except Exception:
            log.warning("Connect handshake failed")
            try:
                await socket.close(code=1013)
            except Exception:
                pass
            if subscription:
                try: await run_in_threadpool(subscription.close)
                except Exception: pass
            if identity and device_id:
                if lease:
                    try: await run_in_threadpool(registry.disconnect, identity.account_id, identity.session_id, device_id, connection_id)
                    except Exception: pass
                elif registered:
                    try: await run_in_threadpool(registry.disconnect, identity.account_id, identity.session_id, device_id)
                    except Exception: pass
                if budget_token:
                    try: await run_in_threadpool(budgets.release, identity.account_id, budget_token)
                    except Exception: pass
            return

        send_lock = asyncio.Lock()

        async def send(value):
            packed = json.dumps(value, separators=(",", ":"), allow_nan=False)
            if len(packed.encode("utf-8")) > MAX_MESSAGE_BYTES:
                return
            async with send_lock:
                await socket.send_text(packed)

        async def close(code):
            async with send_lock:
                try: await socket.close(code=code)
                except Exception: pass

        try:
            await send({"type": "hello", "device_id": device_id, "owner_device_id": owner,
                        "state": _state(snapshot), "devices": device_page["devices"]})
            await run_in_threadpool(events.publish, identity.account_id, {
                "type": "devices", "devices": device_page["devices"],
            })

            async def receive_loop():
                while True:
                    message = await socket.receive()
                    if message["type"] == "websocket.disconnect": return
                    raw = message.get("text")
                    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
                        await close(1009); return
                    try:
                        data = _loads(raw)
                        kind = data.get("type") if isinstance(data, dict) else None
                        if kind == "pong" and set(data) == {"type"}: continue
                        if kind == "claim":
                            claim_fields = {"type", "request_id", "revision", "track_id", "position_seconds", "playing"}
                            if set(data) not in (claim_fields, claim_fields | {"repeat"}, claim_fields | {"shuffle"}, claim_fields | {"repeat", "shuffle"}):
                                raise ValueError
                            state_data = decode_state(json.dumps({
                                "type": "state", "track_id": data["track_id"],
                                "position_seconds": data["position_seconds"], "playing": data["playing"],
                                "revision": data["revision"], "repeat": data.get("repeat", "off"),
                                "shuffle": data.get("shuffle", False),
                            }, separators=(",", ":")))
                            if state_data["revision"] < 1 or not isinstance(data["request_id"], str): raise ValueError
                            log.info("Connect playback claim received")
                            if not await run_in_threadpool(track_exists, identity.account_id, state_data["track_id"]):
                                log.info("Connect playback claim rejected: track unavailable")
                                await send({"type": "error", "code": "track_unavailable"}); continue
                            state = PlaybackState(device_id, state_data["track_id"], state_data["position_seconds"], state_data["playing"], state_data["revision"], state_data["repeat"], state_data["shuffle"])
                            revision = await run_in_threadpool(
                                states.claim, identity, state, state.revision - 1, data["request_id"],
                                channel=events.channel(identity.account_id), connection_id=connection_id,
                            )
                            log.info(
                                "Connect playback claim %s",
                                "accepted" if revision else "rejected: stale state",
                            )
                            await send({"type": "claim_ack", "revision": int(revision)} if revision else {"type": "error", "code": "stale_state"})
                            continue
                        if kind == "state":
                            state_data = decode_state(raw)
                            state = PlaybackState(device_id, state_data["track_id"], state_data["position_seconds"], state_data["playing"], state_data["revision"], state_data["repeat"], state_data["shuffle"])
                            accepted = await run_in_threadpool(states.update, identity, state, state.revision - 1, connection_id=connection_id)
                            if not accepted: await send({"type": "error", "code": "stale_state"}); continue
                            await send({"type": "state_ack", "revision": state.revision})
                            await run_in_threadpool(events.publish, identity.account_id, {
                                "type": "snapshot", "owner_device_id": device_id, "state": _state(state),
                            })
                            continue
                        if kind == "command" and set(data) == {"type", "command"}:
                            command = json.dumps(data["command"], separators=(",", ":"))
                            decode_command(command)
                            accepted = await run_in_threadpool(
                                admit, redis_client, identity, device_id, command,
                                channel=events.channel(identity.account_id), connection_id=connection_id,
                            )
                            if not accepted: await send({"type": "error", "code": "command_rejected"})
                            continue
                        raise ValueError
                    except (ValueError, TypeError, KeyError, RecursionError):
                        await close(1008); return

            async def event_loop():
                while True:
                    event = await run_in_threadpool(subscription.get_message, ignore_subscribe_messages=True, timeout=0.1)
                    if not event or event.get("type") != "message": continue
                    raw_event = event.get("data")
                    if isinstance(raw_event, bytes): raw_event = raw_event.decode("utf-8", "replace")
                    try: value = json.loads(raw_event)
                    except (TypeError, ValueError): continue
                    if not isinstance(value, dict): continue
                    if value.get("type") == "command" and value.get("target_device_id") != device_id: continue
                    await send(value)

            async def heartbeat_loop():
                while True:
                    await asyncio.sleep(20)
                    live = await run_in_threadpool(_identity, {
                        "user_id": identity.account_id, "sid": identity.session_id,
                        "sv": identity.session_version,
                    }, user_store, session_store)
                    if live is None: await close(1008); return
                    ok = await asyncio.gather(
                        run_in_threadpool(registry.renew_connection, identity.account_id, identity.session_id, device_id, connection_id),
                        run_in_threadpool(budgets.renew, identity.account_id, budget_token),
                        run_in_threadpool(registry.heartbeat, identity.account_id, identity.session_id, device_id),
                    )
                    if not all(ok): await close(1013); return
                    await send({"type": "ping"})

            tasks = {asyncio.create_task(receive_loop()), asyncio.create_task(event_loop()), asyncio.create_task(heartbeat_loop())}
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending: task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if task.exception(): raise task.exception()
        except Exception as exc:
            log.warning("Connect socket handler failed (%s)", type(exc).__name__)
            await close(1011)
        finally:
            try:
                await run_in_threadpool(subscription.close)
                await run_in_threadpool(registry.disconnect, identity.account_id, identity.session_id, device_id, connection_id)
                await run_in_threadpool(budgets.release, identity.account_id, budget_token)
                await run_in_threadpool(events.publish, identity.account_id, {
                    "type": "devices", "devices": (await run_in_threadpool(registry.discover, identity.account_id))["devices"],
                })
            except Exception:
                log.warning("Connect socket cleanup incomplete")

    return router
