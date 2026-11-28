"""Unregistered B2 HTTP surface for isolated tests and later reviewed activation.

server.py intentionally does not import or mount this router. The supplied user
resolver must enforce the existing session and account checks on EVERY request.
"""

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from b2_storage import B2Error, B2RangeError


def build_router(adapter, require_user):
    router = APIRouter(prefix="/api/b2/objects")

    @router.get("/{object_id}/lease")
    def lease(object_id: str, purpose: str = "playback", user=Depends(require_user)):
        try:
            url = adapter.playback_url(user["id"], object_id, purpose)
        except B2Error:
            raise HTTPException(404, "Object unavailable") from None
        return Response(
            json.dumps({"url": url}),
            media_type="application/json",
            headers={"Cache-Control": "private, no-store"},
        )

    @router.get("/{object_id}/content")
    def content(
        object_id: str,
        expires: int,
        purpose: str,
        signature: str,
        request: Request,
        user=Depends(require_user),
    ):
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
