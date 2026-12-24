from b2_storage import B2TrackUnmapped
"""Fail-closed B2 HTTP integration with an explicitly configured adapter.

Callers must supply the existing current-session user resolver. The application
only mounts provider capabilities created from validated explicit credentials.
"""

import hashlib
import hmac
import io
import json
import logging
import os
import time
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from sqlalchemy.exc import SQLAlchemyError

from b2_storage import (
    ARTWORK_TYPE,
    AUDIO_TYPES,
    MAX_ARTWORK_OBJECT,
    MAX_OBJECT,
    B2Error,
    B2QuotaError,
    B2ArtworkConflict,
    B2RangeError,
)

logger = logging.getLogger(__name__)


def account_enabled(user_id, enabled=None, accounts=None):
    """Apply the global B2 switch; eligibility is not account-scoped."""
    if enabled is None:
        enabled = os.environ.get("VERVFY_B2_ENABLED", "1")
    if accounts is None:
        accounts = os.environ.get("VERVFY_B2_ACCOUNT_ALLOWLIST", "")
    if enabled != "1" or not isinstance(user_id, str) or not user_id:
        return False
    # Keep the argument for compatibility; legacy allowlists no longer gate B2.
    return True


def artwork_account_enabled(user_id, artwork_enabled=None):
    """Track artwork shares the global B2 capability."""
    if artwork_enabled is None:
        artwork_enabled = os.environ.get("VERVFY_B2_ARTWORK_ENABLED", "1")
    return account_enabled(user_id)


def _require_user(require_user):
    if require_user is None:
        from server import require_api_user

        require_user = require_api_user
    return require_user


def _get_adapter(request, injected):
    # Credentials are never discovered here; startup injects the validated
    # adapter capability.
    adapter = injected or getattr(request.app.state, "b2_storage_adapter", None)
    if adapter is None:
        raise HTTPException(404, "B2 storage is disabled")
    return adapter


def issue_track_lease(adapter, track_id, request, user, purpose="playback"):
    """Return the player-compatible B2 lease after the app's session check."""
    try:
        if purpose not in ("playback", "offline"):
            raise HTTPException(404, "Invalid lease purpose")
        url = adapter.playback_url_for_track(user["id"], track_id, purpose=purpose)
        # Anchor serverTime to the signed lease after DB lookup/signing, so
        # slow object resolution cannot make a fresh 60s offline lease look
        # older than the client's maximum accepted lifetime.
        issued = int(time.time())
    except B2TrackUnmapped:
        return None
    except (B2Error, SQLAlchemyError):
        raise HTTPException(503, "Audio storage unavailable") from None
    if purpose == "offline" and not offline_enabled():
        raise HTTPException(404, "B2 offline access is disabled")
    sid = request.session.get("sid")
    if not sid:
        raise HTTPException(401, "Session required")
    params = parse_qs(urlsplit(url).query)
    proof = _session_proof(adapter, sid, params["signature"][0])
    return Response(
        json.dumps(
            {
                "provider": "b2",
                "url": url + "&session=" + proof,
                "serverTime": issued,
                "expiresAt": int(params["expires"][0]),
            }
        ),
        media_type="application/json",
        headers={"Cache-Control": "private, no-store"},
    )


def offline_enabled():
    import os
    return os.environ.get("VERVFY_B2_OFFLINE_ENABLED") == "1"


def _session_proof(adapter, sid, signature):
    return hmac.new(
        adapter.signer.secret,
        f"b2-session\n{sid}\n{signature}".encode(),
        hashlib.sha256,
    ).hexdigest()


def build_router(
    adapter=None,
    require_user=None,
    require_csrf=None,
    require_writes=None,
    library_factory=None,
    b2_account_enabled=None,
    b2_artwork_enabled=None,
):
    require_user = _require_user(require_user)
    if require_csrf is None:
        from auth import verify_api_csrf

        require_csrf = verify_api_csrf
    if library_factory is None:
        from server import get_library

        library_factory = get_library
    if require_writes is None:
        from server import require_storage_writes_enabled

        require_writes = require_storage_writes_enabled
    router = APIRouter(prefix="/api/b2/objects")

    def authorized(user):
        check = b2_account_enabled or account_enabled
        if not check(user["id"]):
            raise HTTPException(404, "B2 storage is disabled")

    def authorized_artwork(user):
        check = b2_artwork_enabled or artwork_account_enabled
        if not check(user["id"]):
            raise HTTPException(404, "B2 artwork is disabled")

    @router.put("/tracks/{track_id}/artwork")
    async def upload_track_artwork(
        track_id: str,
        request: Request,
        file: UploadFile = File(...),
        user=Depends(require_user),
        _csrf=Depends(require_csrf),
        _writers=Depends(require_writes),
    ):
        authorized_artwork(user)
        current_adapter = _get_adapter(request, adapter)
        if not isinstance(track_id, str) or not 0 < len(track_id) <= 64:
            raise HTTPException(404, "Track not found")
        snapshot = library_factory(user["id"]).get(track_id)
        if snapshot is None:
            raise HTTPException(404, "Track not found")
        raw = bytearray()
        try:
            while chunk := await file.read(65536):
                if len(raw) + len(chunk) > 12 * 1024 * 1024:
                    raise HTTPException(413, "Artwork upload is too large")
                raw.extend(chunk)
        finally:
            await file.close()
        if not raw:
            raise HTTPException(400, "Empty artwork upload")
        try:
            from PIL import Image, ImageOps, UnidentifiedImageError

            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in ("JPEG", "PNG", "WEBP", "AVIF"):
                    raise HTTPException(400, "Unsupported artwork format")
                if (
                    image.width < 1
                    or image.height < 1
                    or image.width * image.height > 20_000_000
                ):
                    raise HTTPException(413, "Artwork dimensions are too large")
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                output = io.BytesIO()
                image.save(output, format="WEBP", quality=82, method=6)
                data = output.getvalue()
        except HTTPException:
            raise
        except (UnidentifiedImageError, OSError, ValueError):
            raise HTTPException(400, "Invalid artwork image") from None
        if not data or len(data) > MAX_ARTWORK_OBJECT:
            raise HTTPException(413, "Compressed artwork is too large")
        try:
            object_id = current_adapter.upload_artwork_for_track(
                user["id"], track_id, data, expected_version=snapshot.media_version, source="user"
            )
        except B2ArtworkConflict:
            raise HTTPException(409, "Track changed during artwork upload") from None
        except B2QuotaError:
            raise HTTPException(413, "Storage or transfer quota reached") from None
        except B2Error:
            raise HTTPException(
                502, "B2 artwork upload could not be confirmed"
            ) from None
        return {
            "track_id": track_id,
            "object_id": str(object_id),
            "content_type": ARTWORK_TYPE,
        }

    @router.get("/tracks/{track_id}/artwork")
    def get_track_artwork(track_id: str, request: Request, user=Depends(require_user)):
        authorized_artwork(user)
        current_adapter = _get_adapter(request, adapter)
        try:
            data, headers = current_adapter.artwork_content_for_track(
                user["id"], track_id
            )
        except B2QuotaError:
            raise HTTPException(429, "Artwork transfer limit reached") from None
        except B2Error:
            raise HTTPException(404, "Artwork unavailable") from None
        return Response(data, media_type=ARTWORK_TYPE, headers=headers)

    @router.get("/{object_id}/lease")
    def lease(
        request: Request,
        object_id: str,
        purpose: str = "playback",
        user=Depends(require_user),
    ):
        authorized(user)
        if purpose != "playback" and not (purpose == "offline" and offline_enabled()):
            raise HTTPException(404, "B2 offline access is disabled")
        current_adapter = _get_adapter(request, adapter)
        try:
            url = current_adapter.playback_url(user["id"], object_id, purpose)
            issued = int(time.time())
        except B2QuotaError:
            raise HTTPException(429, "Playback bandwidth limit reached") from None
        except B2Error:
            raise HTTPException(404, "Object unavailable") from None
        sid = request.session.get("sid")
        if not sid:
            raise HTTPException(401, "Session required")
        params = parse_qs(urlsplit(url).query)
        proof = _session_proof(current_adapter, sid, params["signature"][0])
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
        authorized(user)
        if purpose != "playback" and not (purpose == "offline" and offline_enabled()):
            raise HTTPException(404, "B2 offline access is disabled")
        current_adapter = _get_adapter(request, adapter)
        sid = request.session.get("sid")
        if (
            not sid
            or not session.isascii()
            or not hmac.compare_digest(
                session, _session_proof(current_adapter, sid, signature)
            )
        ):
            raise HTTPException(403, "Playback session expired")
        try:
            data, status, headers = current_adapter.content(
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
        except B2QuotaError:
            raise HTTPException(429, "Playback bandwidth limit reached") from None
        except B2Error:
            raise HTTPException(404, "Object unavailable") from None
        return Response(
            data,
            status_code=status,
            headers=headers,
            media_type="application/octet-stream",
        )

    @router.post("/{object_id}/worker-admission")
    def worker_admission(
        object_id: str,
        expires: int,
        purpose: str,
        signature: str,
        session: str,
        request: Request,
        user=Depends(require_user),
    ):
        """Authorize one private B2 read for the trusted Cloudflare audio Worker.

        The Worker path bypasses the direct-egress ledger because B2-to-Cloudflare
        transfer is covered by the Bandwidth Alliance; session, lease, ownership,
        and byte-range checks remain mandatory.
        """
        try:
            authorized(user)
            if purpose not in ("playback", "offline"):
                raise HTTPException(404, "Worker delivery is disabled")
            if purpose == "offline" and not offline_enabled():
                raise HTTPException(404, "B2 offline access is disabled")
            if purpose == "offline" and request.headers.get("range"):
                raise HTTPException(416, "Offline download requires the complete object")
            current_adapter = _get_adapter(request, adapter)
        except HTTPException as exc:
            # Keep the public response generic; record only a safe failure class.
            detail = str(exc.detail)
            if detail == "B2 storage is disabled":
                category = "b2_disabled"
            elif detail == "B2 offline access is disabled":
                category = "offline_delivery_disabled"
            elif detail == "Worker delivery is disabled":
                category = "worker_delivery_disabled"
            else:
                category = "authorization_precheck_rejected"
            logger.warning(
                "B2 worker admission precheck rejected: reason=%s status=%s",
                category,
                exc.status_code,
            )
            raise
        sid = request.session.get("sid")
        if (
            not sid
            or not session.isascii()
            or not hmac.compare_digest(
                session, _session_proof(current_adapter, sid, signature)
            )
        ):
            logger.warning("B2 worker admission rejected: session_proof_invalid")
            raise HTTPException(403, "Playback session expired")
        try:
            admission = current_adapter.authorize_external_content(
                user["id"],
                object_id,
                expires,
                purpose,
                signature,
                request.headers.get("range"),
            )
        except B2RangeError as exc:
            logger.warning("B2 worker admission rejected: invalid_range")
            raise HTTPException(
                416,
                "Invalid byte range",
                headers={"Content-Range": f"bytes */{exc.size}"},
            ) from None
        except B2QuotaError:
            logger.warning("B2 worker admission rejected: quota")
            raise HTTPException(429, "Playback bandwidth limit reached") from None
        except B2Error as exc:
            reason = str(exc)
            if reason == "Playback lease expired or invalid":
                category = "lease_expired_or_invalid"
            elif reason == "Playback lease invalid":
                category = "lease_signature_invalid"
            elif reason == "Object unavailable":
                category = "object_unavailable_or_not_owned"
            else:
                category = "storage_policy_rejected"
            logger.warning("B2 worker admission rejected: %s", category)
            raise HTTPException(404, "Object unavailable") from None
        return Response(
            json.dumps(admission),
            media_type="application/json",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.put("/tracks/{track_id}/audio")
    async def upload_track_audio(
        track_id: str,
        request: Request,
        file: UploadFile = File(...),
        user=Depends(require_user),
        _csrf=Depends(require_csrf),
        _writers=Depends(require_writes),
    ):
        """Attach a byte-identical B2 copy to an existing account-owned track.

        This isolated route never replaces the Supabase reference. Mapping and
        shared retained-byte admission are enforced by the private DB functions.
        """
        authorized(user)
        current_adapter = _get_adapter(request, adapter)
        if not isinstance(track_id, str) or len(track_id) != 64:
            raise HTTPException(404, "Track audio unavailable")
        try:
            int(track_id, 16)
        except ValueError:
            raise HTTPException(404, "Track audio unavailable") from None
        library = library_factory(user["id"])
        info = library.audio_info(track_id)
        if info is None:
            raise HTTPException(404, "Track not found")
        filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        content_type = {
            "mp3": "audio/mpeg",
            "mp2": "audio/mpeg",
            "m4a": "audio/mp4",
            "mp4": "audio/mp4",
            "flac": "audio/flac",
            "ogg": "audio/ogg",
            "wav": "audio/wav",
            "aac": "audio/aac",
        }.get(suffix)
        if content_type not in AUDIO_TYPES:
            raise HTTPException(400, "Unsupported audio format")
        data = bytearray()
        try:
            while chunk := await file.read(1024 * 1024):
                if len(data) + len(chunk) > MAX_OBJECT:
                    raise HTTPException(413, "Audio exceeds the B2 object limit")
                data.extend(chunk)
        finally:
            await file.close()
        digest = sha256(data).hexdigest()
        if not data or digest != track_id or len(data) != info.size_bytes:
            raise HTTPException(409, "Upload does not match the existing track")
        try:
            object_id = current_adapter.upload_for_track(
                user["id"], track_id, bytes(data), content_type
            )
        except B2QuotaError:
            raise HTTPException(413, "Storage or transfer quota reached") from None
        except B2Error:
            raise HTTPException(502, "B2 upload could not be confirmed") from None
        return {"track_id": track_id, "object_id": str(object_id), "provider": "b2"}

    return router


def build_track_router(adapter, require_user=None):
    """Dormant track lease endpoint matching the existing player URL contract."""
    require_user = _require_user(require_user)
    router = APIRouter()

    @router.get("/api/tracks/{track_id}/playback-lease")
    def lease(track_id: str, request: Request, user=Depends(require_user)):
        result = issue_track_lease(adapter, track_id, request, user)
        if result is None:
            raise HTTPException(404, "Track audio unavailable")
        return result

    return router
