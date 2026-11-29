"""Unregistered B2 HTTP surface for isolated tests and later reviewed activation.

server.py intentionally does not import or mount this router. The supplied user
resolver must enforce the existing session and account checks on EVERY request.
"""

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from b2_storage import B2Error, B2RangeError


def build_router(adapter, require_user=None):
    if require_user is None:
        from server import require_api_user

        require_user = require_api_user
    router = APIRouter(prefix="/api/b2/objects")

    def session_proof(sid, signature):
        return hmac.new(
            adapter.signer.secret,
            f"b2-session\n{sid}\n{signature}".encode(),
            hashlib.sha256,
        ).hexdigest()

    @router.get("/{object_id}/lease")
    def lease(
        request: Request,
        object_id: str,
        purpose: str = "playback",
        user=Depends(require_user),
    ):
        try:
            issued = int(time.time())
            url = adapter.playback_url(user["id"], object_id, purpose)
        except B2Error:
            raise HTTPException(404, "Object unavailable") from None
        sid = request.session.get("sid")
        if not sid:
            raise HTTPException(401, "Session required")
        params = parse_qs(urlsplit(url).query)
        proof = session_proof(sid, params["signature"][0])
        return Response(
            json.dumps(
                {
                    "url": url + "&session=" + proof,
                    "serverTime": issued,
                    "expiresAt": int(params["expires"][0]),
                }
            ),
            media_type="application/json",
            headers={"Cache-Control": "private, no-store"},
        )

    @router.get("/{object_id}/content")
    def content(
        object_id: str,
        expires: int,
        purpose: str,
        signature: str,
        session: str,
        request: Request,
        user=Depends(require_user),
    ):
        sid = request.session.get("sid")
        if (
            not sid
            or not session.isascii()
            or not hmac.compare_digest(session, session_proof(sid, signature))
        ):
            raise HTTPException(403, "Playback session expired")
        try:
            data, status, headers = adapter.content(
                user["id"],
                object_id,
                expires,
                purpose,
                signature,
                request.headers.get("range"),
            )
        except B2RangeError as exc:
            raise HTTPException(
                416,
                "Invalid byte range",
                headers={"Content-Range": f"bytes */{exc.size}"},
            ) from None
        except B2Error:
            raise HTTPException(404, "Object unavailable") from None
        return Response(
            data,
            status_code=status,
            headers=headers,
            media_type="application/octet-stream",
        )

    return router
