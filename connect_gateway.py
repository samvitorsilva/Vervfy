"""Dormant gateway factory. No playback commands are executed."""
from fastapi import APIRouter, WebSocket
from starlette.concurrency import run_in_threadpool

from connect_security import origin_allowed, validate_identity


def build_router(*, enabled, allowed_origins, user_store, session_store):
    router = APIRouter()
    origins = frozenset(allowed_origins)

    @router.websocket("/api/connect/ws")
    async def connect(socket: WebSocket):
        if not enabled or not origin_allowed(socket.headers.get("origin"), origins):
            await socket.close(code=1008)
            return
        try:
            identity = await run_in_threadpool(
                validate_identity, socket.scope.get("session"), user_store, session_store
            )
        except Exception:
            await socket.close(code=1011)
            return
        if identity is None:
            await socket.close(code=1008)
            return
        # Until command delivery and connection budgets are implemented,
        # refuse persistent connections even when explicitly enabled.
        await socket.close(code=1013)

    return router
