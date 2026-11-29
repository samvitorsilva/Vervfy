Warning: truncated output (original token count: 48569)
Total output lines: 5015

#!/usr/bin/env python3
"""Vervfy — music library and playback API."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import time
import unicodedata
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
import redis
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

import audio_security
import audio_store
import auth
import email_smtp
import google_oauth
import password_reset
import staging_guard
import storage_lifecycle
import upload_queue
from b2_routes import account_enabled as b2_account_enabled
from b2_routes import build_router as build_b2_router
from b2_routes import issue_track_lease as issue_b2_track_lease
from b2_storage import B2Error
from b2_storage import configured_adapter as configured_b2_adapter
from runtime_environment import runtime_environment

# Password/Google authentication must not require the optional WebAuthn stack.
# Keep its implementation and migrations intact, but load them only on opt-in.
_webauthn_enabled = os.environ.get("VERVFY_WEBAUTHN_ENABLED", "0")
if _webauthn_enabled not in {"0", "1"}:
    raise RuntimeError("Invalid WebAuthn enable flag")
account_transactions = passkey_enrollment = passkey_schema = passkeys = None
if _webauthn_enabled == "1":
    import account_transactions
    import passkey_enrollment
    import passkey_schema
    import passkeys
from artist_images import (
    TheAudioDBQueue,
    artists_from_credit,
    normalize_artist_name,
)
from artist_images import (
    is_stale as artist_image_is_stale,
)
from cover_art import schedule_cover_resolution
from database import engine
from db import (
    ArtistImage,
    ArtistPhoto,
    Favorite,
    Playlist,
    PlaylistTrack,
    ProviderIdentity,
    SessionLocal,
    TrackListen,
    TrackRecord,
    UploadJob,
    User,
    tenant_session,
)
from library import (
    AUDIO_EXTENSIONS,
    EXECUTABLE_UPLOAD_SUFFIXES,
    AudioUnavailableError,
    Library,
    UploadQuotaExceeded,
    track_id_for_file,
)
from request_limits import RequestSizeLimitMiddleware

ArtistProfileLanguage = Literal["en", "pt-BR", "fr", "es"]

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
SECRET_KEY_PATH = DATA_DIR / ".secret_key"


def _load_or_create_secret_key() -> str:
    """Persist a random session-signing key across restarts.

    Prefers the VERVFY_SECRET_KEY env var (set this in production so the
    key isn't just a file sitting next to the app). Falls back to a
    generated key stored under data/ for local/dev use.
    """
    # Keep the old Auralis name as a migration path for existing deployments.
    # Render instances have ephemeral disks, so a stable environment key is
    # required or every redeploy invalidates all signed session cookies.
    env_key = os.environ.get("VERVFY_SECRET_KEY") or os.environ.get("AURALIS_SECRET_KEY")
    if env_key:
        return env_key
    if is_production:
        raise RuntimeError("VERVFY_SECRET_KEY is required in production")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SECRET_KEY_PATH.is_file():
        return SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
    key = secrets.token_hex(32)
    SECRET_KEY_PATH.write_text(key, encoding="utf-8")
    try:
        os.chmod(SECRET_KEY_PATH, 0o600)
    except OSError:
        pass
    return key


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await run_in_threadpool(startup)
        yield
    finally:
        close_b2_adapter(_app)
        close_audio_store()


_enable_docs = os.environ.get("VERVFY_ENABLE_DOCS") == "1"
app = FastAPI(
    title="Vervfy",
    version="1.0",
    docs_url="/docs" if _enable_docs else None,
    redoc_url="/redoc" if _enable_docs else None,
    openapi_url="/openapi.json" if _enable_docs else None,
    lifespan=lifespan,
    # Behind TLS termination the socket scheme is HTTP. Never build automatic
    # absolute slash redirects from it or from unverified forwarding headers.
    redirect_slashes=False,
)


def require_storage_writes_enabled() -> None:
    try:
        storage_lifecycle.require_storage_writes_enabled()
    except storage_lifecycle.StorageWritersPaused as exc:
        raise HTTPException(
            status_code=503,
            detail="Storage changes are temporarily paused",
            headers={"Retry-After": "60"},
        ) from exc


def close_audio_store() -> None:
    audio_store.close_client()
    if google_oauth_service is not None:
        google_oauth_service.close()


def close_b2_adapter(application: FastAPI = app) -> None:
    adapter = getattr(application.state, "b2_storage_adapter", None)
    application.state.b2_storage_adapter = None
    close = getattr(getattr(adapter, "client", None), "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - shutdown must continue without leaking details
            log.warning("B2 client shutdown failed; details omitted")


# Provisional until startup reads the DB; must exist so /register never AttributeErrors
# if a request somehow arrives before the startup hook finishes.
app.state.is_first_account = True
app.state.b2_storage_adapter = None
app.state.supabase_storage_status = "unverified"
environment = runtime_environment()
staging_guard.validate_runtime_redis_url(
    os.environ.get("REDIS_URL"), environment, os.environ
)
is_production = environment in {"production", "prod"}
async_uploads = os.environ.get("VERVFY_ASYNC_UPLOADS") == "1"
https_only = (
    os.environ.get("VERVFY_HTTPS_ONLY")
    or os.environ.get("AURALIS_HTTPS_ONLY", "0")
) == "1"
if is_production and not https_only:
    raise RuntimeError("VERVFY_HTTPS_ONLY=1 is required in production")
if is_production and not os.environ.get("REDIS_URL"):
    raise RuntimeError("REDIS_URL is required in production for distributed rate limiting")
# For same-origin app hosting, lax is sufficient; only use the stricter None
# setting when explicitly needed.
configured_same_site = (
    os.environ.get("VERVFY_COOKIE_SAME_SITE")
    or os.environ.get("AURALIS_COOKIE_SAME_SITE", "lax")
).lower()
if configured_same_site not in {"lax", "strict", "none"}:
    configured_same_site = "lax"
if is_production and configured_same_site == "none" and not https_only:
    raise RuntimeError("SameSite=None requires HTTPS in production")
app.add_middleware(
    CORSMiddleware,
    # CORS only — never use this value as an auth redirect Location.
    allow_origins=[os.environ.get("FRONTEND_URL", "http://localhost:8000")],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token"],
)

MAX_UPLOAD_BYTES = int(os.environ.get("VERVFY_MAX_UPLOAD_MB", "50")) * 1024 * 1024
MAX_TRACK_COVER_BYTES = 5 * 1024 * 1024
MULTIPART_UPLOAD_OVERHEAD_BYTES = 1024 * 1024
# Keep the streaming guard inside the HTTP middleware so receive exceptions
# reach FastAPI directly, without an intervening task-group exception wrapper.
app.add_middleware(
    RequestSizeLimitMiddleware,
    audio_bytes=MAX_UPLOAD_BYTES,
    image_bytes=MAX_TRACK_COVER_BYTES,
    overhead=MULTIPART_UPLOAD_OVERHEAD_BYTES,
)

UPLOADS_PER_10MIN = int(os.environ.get("VERVFY_UPLOADS_PER_10MIN", "60"))
UPLOAD_CONCURRENCY = max(1, int(os.environ.get("VERVFY_UPLOAD_CONCURRENCY", "2")))
upload_processing_semaphore = asyncio.Semaphore(UPLOAD_CONCURRENCY)


def limit_upload_processing(handler):
    @functools.wraps(handler)
    async def limited(*args, **kwargs):
        async with upload_processing_semaphore:
            return await handler(*args, **kwargs)
    return limited


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    # Resolve before any limiter/authentication call and translate errors here:
    # FastAPI's exception handler is inside this HTTP middleware.
    try:
        auth.client_ip(request)
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        return JSONResponse(
            {"detail": "Invalid forwarded client address"}, status_code=400,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    path = request.url.path
    if passkey_config is None and (
        path.startswith("/api/account/passkeys/")
        or path == "/api/account/security-methods"
    ):
        return JSONResponse(
            {"detail": "Not found"}, status_code=404,
            headers={"Cache-Control": "private, no-store"},
        )
    if path in {
        "/api/auth/google/start",
        "/api/auth/google/callback",
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        "/api/auth/verify-reset-email",
    }:
        try:
            allowed = await run_in_threadpool(
                request_throttle.allow,
                f"auth:{auth.client_ip(request)}:{path}",
                30,
                15 * 60,
            )
        except RuntimeError:
            if path in {
                "/api/auth/forgot-password",
                "/api/auth/reset-password",
                "/api/auth/verify-reset-email",
            }:
                _log_password_recovery_diagnostic(
                    "rate_limiter", "middleware_backend_unavailable"
                )
            return JSONResponse(
                {"detail": "Rate-limit service unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        if not allowed:
            return JSONResponse(
                {"detail": "Too many requests"},
                status_code=429,
                headers={"Retry-After": "900", "Cache-Control": "no-store"},
            )
    elif request.method in {"POST", "PUT", "DELETE", "PATCH"}:
        if path.startswith("/api/"):
            is_upload = path in {"/api/library/upload", "/api/account/photo"} or (
                request.method == "PUT"
                and path.startswith("/api/b2/objects/tracks/")
            ) or (
                request.method == "PUT"
                and (path.endswith("/cover") or path == "/api/artists/photo")
            )
            limit, window = (UPLOADS_PER_10MIN, 10 * 60) if is_upload else (120, 60)
            identity = request.session.get("user_id") or auth.client_ip(request)
            throttle_path = (
                "/api/library/upload" if is_upload else "mutations"
            )
            key = f"api:{identity}:{throttle_path}"
            try:
                allowed = await run_in_threadpool(
                    request_throttle.allow, key, limit, window
                )
            except RuntimeError:
                return JSONResponse({"detail": "Rate-limit service unavailable"}, status_code=503)
            if not allowed:
                return JSONResponse(
                    {"detail": "Too many requests"},
                    status_code=429,
                    headers={"Retry-After": str(window)},
                )
        elif path in {
            "/login",
            "/register",
        }:
            try:
                allowed = await run_in_threadpool(
                    request_throttle.allow,
                    f"auth:{auth.client_ip(request)}:{path}",
                    30,
                    15 * 60,
                )
            except RuntimeError:
                return JSONResponse(
                    {"detail": "Rate-limit service unavailable"},
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
            if not allowed:
                return JSONResponse(
                    {"detail": "Too many requests"},
                    status_code=429,
                    headers={"Retry-After": "900", "Cache-Control": "no-store"},
                )
    response = await call_next(request)
    if path.startswith("/api/account/passkeys/") or path in {
        "/api/account/email",
        "/api/account/password",
        "/api/account/logout-all",
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        "/api/auth/verify-reset-email",
    }:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Pragma"] = "no-cache"
    if path in {
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        "/api/auth/verify-reset-email",
    }:
        response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault("Content-Security-Policy-Report-Only", CSP_REPORT_ONLY)
    if request.method == "GET" and request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
    if https_only:
        response.headers.setdefault("Strict-Transport-Security", "max-age=15552000")
    return response


SESSION_SECRET = _load_or_create_secret_key()
app.state.session_secret = SESSION_SECRET
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="auralis_session",
    same_site=configured_same_site,
    https_only=https_only,
    max_age=60 * 60 * 24 * 30,  # 30 days
)

user_store = auth.UserStore()
request_throttle = auth.RequestThrottle(os.environ.get("REDIS_URL"))
audiodb_queue = TheAudioDBQueue(request_throttle.allow)
login_throttle = auth.LoginThrottle(limiter=request_throttle)
signup_throttle = auth.SignupThrottle(limiter=request_throttle)
# Truthy REDIS_URL selects the durable Postgres allowlist (not Redis itself).
session_store = auth.SessionStore(os.environ.get("REDIS_URL"))
password_reset_store = password_reset.PasswordResetStore(os.environ.get("REDIS_URL"))
email_verification_store = password_reset.EmailVerificationStore(
    os.environ.get("REDIS_URL")
)
email_sender = email_smtp.EmailSender()
password_reset_logger = logging.getLogger("vervfy.password_reset")
PASSWORD_RESET_GENERIC = (
    "If an account exists for that email, we sent password reset instructions."
)
PASSWORD_RESET_EMAIL_VERIFICATION_GENERIC = (
    "If you own this email address, reset instructions will arrive shortly."
)
PASSWORD_RESET_IP_LIMIT = 5
PASSWORD_RESET_EMAIL_LIMIT = 3
PASSWORD_RESET_WINDOW_SECONDS = 15 * 60


def _log_password_recovery_diagnostic(
    stage: str,
    reason: str,
    *,
    level: int = logging.WARNING,
) -> None:
    password_reset_logger.log(
        level,
        "password_recovery_diagnostic stage=%s reason=%s",
        stage,
        reason,
        extra={
            "event": "password_recovery_diagnostic",
            "recovery_stage": stage,
            "recovery_reason": reason,
        },
    )


def _password_recovery_enabled() -> bool:
    return os.environ.get("VERVFY_PASSWORD_RECOVERY_ENABLED", "").strip() == "1"


def _require_password_recovery_enabled() -> None:
    if not _password_recovery_enabled():
        _log_password_recovery_diagnostic(
            "feature_flag",
            "disabled",
            level=logging.INFO,
        )
        raise HTTPException(
            status_code=503,
            detail="Service temporarily unavailable, try again shortly",
        )


passkey_config = passkeys.Config.from_environment() if passkeys is not None else None
passkey_redis = None
passkey_assertions = None
passkey_registration = None
passkey_recovery = None
if passkey_config is not None:
    passkey_redis_url = os.environ.get("REDIS_URL", "").strip()
    if not passkey_redis_url:
        raise RuntimeError("REDIS_URL is required when WebAuthn is enabled")
    passkey_redis = redis.Redis.from_url(
        passkey_redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )
    passkey_challenges = passkeys.ChallengeStore(passkey_redis)
    passkey_gate = passkey_enrollment.SecurityGate(passkey_redis, session_store)
    passkey_assertions = passkeys.AssertionService(passkey_config, passkey_challenges)
    passkey_registration = passkey_enrollment.RegistrationService(
        passkey_config, passkey_challenges, passkey_gate
    )
    passkey_recovery = passkey_enrollment.RecoveryCodes(passkey_config, passkey_gate)


class PasskeyRequestLimiter:
    SCRIPT = """
    local allowed=1
    for i=1,#KEYS do
        local count=redis.call('INCR',KEYS[i])
        if count==1 then redis.call('EXPIRE',KEYS[i],ARGV[1]) end
        if count>tonumber(ARGV[2]) then allowed=0 end
    end
    return allowed
    """

    def __init__(self, client):
        self.client = client

    def check(self, request: Request, binding: passkeys.Binding, scope: str) -> None:
        ip_digest = hashlib.sha256(auth.client_ip(request).encode()).hexdigest()
        session_digest = binding.session_digest
        account_digest = hashlib.sha256(binding.user_id.encode()).hexdigest()
        keys = [
            f"vervfy:passkey:api:{scope}:account:{account_digest}",
            f"vervfy:passkey:api:{scope}:session:{session_digest}",
            f"vervfy:passkey:api:{scope}:ip:{ip_digest}",
        ]
        try:
            allowed = self.client.eval(self.SCRIPT, len(keys), *keys, 900, 30)
        except redis.RedisError:
            raise HTTPException(
                status_code=503, detail="Passkey service temporarily unavailable"
            ) from None
        if int(allowed) != 1:
            raise HTTPException(
                status_code=429,
                detail="Too many passkey requests",
                headers={"Retry-After": "900"},
            )


passkey_request_limiter = (
    PasskeyRequestLimiter(passkey_redis) if passkey_redis is not None else None
)


def _passkey_services():
    if passkey_config is None:
        raise HTTPException(status_code=404, detail="Not found")
    if (
        passkey_assertions is None
        or passkey_registration is None
        or passkey_recovery is None
        or passkey_request_limiter is None
    ):
        raise HTTPException(
            status_code=503, detail="Passkey service temporarily unavailable"
        )
    return (
        passkey_assertions,
        passkey_registration,
        passkey_recovery,
        passkey_request_limiter,
    )


def _passkey_binding(request: Request, user: User, action: str) -> passkeys.Binding:
    session_id = request.session.get("sid")
    session_version = request.session.get("sv")
    if (
        not isinstance(session_id, str)
        or not session_id
        or type(session_version) is not int
        or session_version != user["session_version"]
    ):
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return passkeys.Binding(user["id"], session_id, session_version, action)
    except passkeys.PasskeyError:
        raise HTTPException(status_code=400, detail="Invalid passkey request") from None


def _check_passkey_rate(
    request: Request, binding: passkeys.Binding, scope: str
) -> None:
    _passkey_services()
    passkey_request_limiter.check(request, binding, scope)


def _passkey_error(exc: passkeys.PasskeyError) -> HTTPException:
    if isinstance(exc, passkeys.PasskeyUnavailable):
        return HTTPException(
            status_code=503, detail="Passkey service temporarily unavailable"
        )
    return HTTPException(status_code=400, detail="Passkey request could not be completed")


google_oauth_config = google_oauth.GoogleOAuthConfig.from_environment()
if google_oauth_config is not None and configured_same_site != "lax":
    raise RuntimeError("Google OAuth requires VERVFY_COOKIE_SAME_SITE=lax")
google_oauth_service = (
    google_oauth.GoogleOAuthService(google_oauth_config)
    if google_oauth_config is not None
    else None
)
log = logging.getLogger("vervfy")
logging.getLogger("uvicorn.access").addFilter(google_oauth.OAuthAccessLogFilter())


def configure_b2_adapter() -> None:
    """Install B2 only when startup configuration opts in successfully."""
    close_b2_adapter(app)
    try:
        app.state.b2_storage_adapter = configured_b2_adapter()
    except B2Error as exc:
        # Bad B2 settings must not take Supabase offline. Routes stay closed
        # and existing Supabase leases remain the fallback.
        app.state.b2_storage_adapter = None
        log.warning("B2 remains disabled: %s", exc)


USER_QUOTA_BYTES = int(os.environ.get("VERVFY_USER_QUOTA_MB", "150")) * 1024 * 1024
MAX_TRACKS_PER_USER = int(os.environ.get("VERVFY_MAX_TRACKS_PER_USER", "200"))
MAX_PROFILE_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PROFILE_PHOTO_DIMENSION = 8192
MAX_PROFILE_PHOTO_PIXELS = 12_000_000
MAX_TRACK_COVER_DIMENSION = 8192
MAX_TRACK_COVER_PIXELS = 12_000_000
IMAGE_UPLOAD_FORMATS = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".gif": "GIF",
}
STATIC_IMAGE_UPLOAD_FORMATS = {
    extension: image_format
    for extension, image_format in IMAGE_UPLOAD_FORMATS.items()
    if image_format != "GIF"
}
MAX_ARTIST_PHOTO_BYTES = 5 * 1024 * 1024
MAX_ARTIST_PHOTO_DIMENSION = 800
MAX_ARTIST_PROFILE_CACHE_ENTRIES = 1024
CSP_REPORT_ONLY = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob: https://*.theaudiodb.com https://theaudiodb.com "
        "https://coverartarchive.org https://*.archive.org https://archive.org https://*.supabase.co; "
        "media-src 'self' blob: https://*.supabase.co; "
        "connect-src 'self' https://*.supabase.co; "
        "frame-ancestors 'none'"
)

_libraries: dict[str, Library] = {}
_artist_profile_cache: dict[str, tuple[float, dict[str, str] | None]] = {}


def _artist_search_key(name: str) -> str:
    """Normalize artist credits for manual profiles and Wikipedia matching."""
    normalized = unicodedata.normalize("NFKD", name)
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    # Stylized credits: A$AP↔ASAP, Florence + The Machine↔Florence and the Machine.
    normalized = normalized.replace("$", "s")
    normalized = re.sub(r"(?<=[A-Za-z])!(?=[A-Za-z])", "i", normalized)
    normalized = re.sub(r"\s*[&+]\s*", " and ", normalized)
    return "".join(c.lower() for c in normalized if c.isalnum())


def _cache_artist_result(cache, key: str, value, expires_at: float) -> None:
    now = time.monotonic()
    for cached_key, (expiry, _) in list(cache.items()):
        if expiry <= now:
            del cache[cached_key]
    if len(cache) >= MAX_ARTIST_PROFILE_CACHE_ENTRIES and key not in cache:
        del cache[min(cache, key=lambda item: cache[item][0])]
    cache[key] = (expires_at, value)


def _artist_name_candidates(name: str) -> list[str]:
    full_name = name.strip()
    if not full_name:
        return []
    has_list_sep = re.search(
        r"[,;/]|\bfeat(?:uring)?\.?\b|\bft\.?\b|\bwith\b",
        full_name,
        flags=re.IGNORECASE,
    )
    if has_list_sep:
        parts = re.split(
            r"\s*(?:,|;|/|\bfeat(?:uring)?\.?\b|\bft\.?\b|\bwith\b)\s*",
            full_name,
            flags=re.IGNORECASE,
        )
        parts = [
            piece
            for part in parts
            for piece in re.split(r"\s+(?:&|and)\s+", part, flags=re.IGNORECASE)
        ]
    else:
        parts = [full_name]

    candidates: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = re.sub(r"\s+", " ", part.strip(" \t-–—·•")).strip()
        key = _artist_search_key(cleaned)
        if cleaned and key not in seen:
            seen.add(key)
            candidates.append(cleaned)
    return candidates


# These entries are manually maintained profiles with artist-specific sources.
_VERIFIED_ARTIST_PROFILES: dict[str, dict[str, str]] = {
    "tatemcrae": {
        "bio": (
            "Tate McRae is a Canadian singer, songwriter, and dancer who first "
            "rose to prominence as a dancer before launching her music career."
        ),
        "genre": "Pop",
        "highlights": "Canadian singer, songwriter, and dancer.",
        "website": "https://www.tatemcrae.com/",
        "website_label": "Official artist website",
        "source": "Wikipedia",
        "source_url": "https://en.wikipedia.org/wiki/Tate_McRae",
    },
    "morada": {
        "bio": (
            "MORADA is a Brazilian contemporary Christian band formed in 2009 "
            "in Fernandópolis, São Paulo."
        ),
        "genre": "Contemporary Christian music",
        "formed_year": "2009",
        "highlights": "Formed in Fernandópolis, São Paulo, in 2009.",
        "website": "https://www.youtube.com/watch?v=ePdRgBWhvog",
        "website_label": "Official music video",
        "source": "MORADA artist biography",
        "source_url": "https://jairproducoes.com.br/morada",
    },
    "tommybueno": {
        "bio": (
            "Tommy Bueno is a Buenos Aires–based artist whose catalog includes "
            "the releases Visionario and Atmósfera."
        ),
        "highlights": "Catalog includes the releases Visionario and Atmósfera.",
        "website": "https://linktr.ee/tommybueno",
        "website_label": "Official artist page",
        "source": "Tommy Bueno official artist page",
        "source_url": "https://linktr.ee/tommybueno",
    },
    "obros": {
        "bio": (
            "O'Bros are a German Christian hip-hop duo from Munich. Their "
            "music brings hip-hop together with Christian faith."
        ),
        "genre": "Christian hip-hop",
        "highlights": "Munich duo known for bringing hip-hop together with Christian faith.",
        "website": "https://obros.eu/presse/",
        "website_label": "Official artist site",
        "source": "O'Bros official artist site",
        "source_url": "https://obros.eu/presse/",
    },
    "kallysmashupcast": {
        "bio": (
            "KALLY'S Mashup Cast is the credited ensemble for music from "
            "Nickelodeon's KALLY'S Mashup television series."
        ),
        "highlights": "Credited ensemble for music from Nickelodeon's KALLY'S Mashup television series.",
        "website": "https://www.youtube.com/watch?v=SRQdCfYQJAU",
        "website_label": "Official music video",
        "source": "KALLY'S Mashup official artist channel",
        "source_url": "https://www.youtube.com/watch?v=SRQdCfYQJAU",
    },
    "viclucas": {
        "bio": (
            "Vic Lucas is an Afrobeat artist whose music draws on Nigerian, "
            "South African, and U.S. influences, with faith and gratitude at "
            "its core."
        ),
        "genre": "Afrobeat",
        "highlights": "Music blends Nigerian, South African, and U.S. influences.",
        "website": "https://www.viclucas.com/",
        "website_label": "Official artist site",
        "source": "Vic Lucas official artist site and artist profile",
        "source_url": "https://www.viclucas.com/",
    },
    "kaimalachi": {
        "bio": (
            "Kai Malachi is a cinematic gospel, soul, and alternative R&B "
            "project created, produced, and directed by Tim Vishnevskiy."
        ),
        "genre": "Cinematic gospel, soul, alternative R&B",
        "highlights": "A project created, produced, and directed by Tim Vishnevskiy.",
        "website": "https://kaimalachi.com/",
        "website_label": "Official artist site",
        "source": "Kai Malachi official artist site and artist profile",
        "source_url": "https://kaimalachi.com/",
    },
    "ajvitanza": {
        "bio": (
            "AJ Vitanza is a pop artist whose official site presents the "
            "nine-track debut EP Plastic Heart."
        ),
        "genre": "Pop",
        "highlights": "Released the nine-track debut EP Plastic Heart.",
        "website": "https://ajvitanza.com/",
        "website_label": "Official artist site",
        "source": "AJ Vitanza official artist site",
        "source_url": "https://ajvitanza.com/",
    },
    "mielsanmarcos": {
        "bio": (
            "Miel San Marcos is a Guatemalan Christian band founded in 2000 "
            "by brothers Josh, Luis, and Samy Morales."
        ),
        "genre": "Contemporary Christian music",
        "formed_year": "2000",
        "highlights": "Founded in 2000 by brothers Josh, Luis, and Samy Morales.",
        "website": "https://www.mielsanmarcos.org/artist",
        "website_label": "Official artist site",
        "source": "Miel San Marcos official artist site",
        "source_url": "https://www.mielsanmarcos.org/artist",
    },
    "josephobrien": {
        "bio": (
            "Joseph O'Brien is a Nashville-based singer-songwriter. He is a "
            "Gotee Records artist whose music aims to encourage listeners in "
            "their faith."
        ),
        "genre": "Christian music",
        "label": "Gotee Records",
        "highlights": "Nashville-based singer-songwriter and a Gote…33569 tokens truncated…or key, name in normalized_names.items():
        cached = cached_by_key.get(key)
        cached_value = (
            {
                "audiodb_id": cached.audiodb_id,
                "image_url": cached.image_url,
                "banner_url": cached.banner_url,
                "status": cached.status,
                "fetched_at": cached.fetched_at.isoformat(),
            }
            if cached is not None
            else {
                "audiodb_id": None,
                "image_url": None,
                "banner_url": None,
                "status": "pending",
                "fetched_at": None,
            }
        )
        pending = artist_image_is_stale(
            {
                "status": cached.status,
                "fetched_at": cached.fetched_at,
            }
            if cached is not None
            else None
        )
        if pending:
            audiodb_queue.enqueue(name)
        photo_key = _artist_search_key(name)
        cached_value["user_photo_url"] = (
            "/api/artists/photo?name=" + quote(name, safe="")
            if photo_key in user_photos
            else None
        )
        cached_value["pending"] = pending
        result[key] = cached_value
    return {"artists": result}


@app.get("/api/artists/photo")
def artist_photo(
    name: str = Query(min_length=1, max_length=200),
    user=Depends(require_api_user),
) -> Response:
    photo = _artist_photo_for_user(user["id"], name.strip())
    if not photo:
        raise HTTPException(status_code=404, detail="No artist photo")
    storage_path = photo.get("storage_path")
    if isinstance(storage_path, str) and storage_path:
        try:
            signed_url = audio_store.create_signed_url(
                storage_path, expires_in=7 * 24 * 60 * 60
            )
        except audio_store.StorageError as exc:
            log.error("Could not create artist image URL: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="Artist image storage is temporarily unavailable",
            ) from exc
        return RedirectResponse(
            signed_url,
            status_code=307,
            headers={"Cache-Control": "private, max-age=86400"},
        )
    data = photo.get("jpeg_data")
    if not isinstance(data, bytes):
        raise HTTPException(status_code=404, detail="No artist photo")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Length": str(len(data)),
            "X-Artist-Photo-Source": str(photo["source"]),
        },
    )


@app.put(
    "/api/artists/photo", dependencies=[Depends(require_storage_writes_enabled)]
)
@limit_upload_processing
async def upload_artist_photo(
    request: Request,
    name: str = Form(..., min_length=1, max_length=200),
    file: UploadFile = File(...),
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    normalized_name = _artist_search_key(name.strip())
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Invalid artist name")
    expected_format = _image_upload_format(
        file.filename or "", STATIC_IMAGE_UPLOAD_FORMATS
    )
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_ARTIST_PHOTO_BYTES + MULTIPART_UPLOAD_OVERHEAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Artist photo upload exceeds the 5 MB size limit",
                )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid upload size") from None
    data = bytearray()
    try:
        while part := await file.read(64 * 1024):
            data.extend(part)
            if len(data) > MAX_ARTIST_PHOTO_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Artist photo upload exceeds the 5 MB size limit",
                )
        jpeg_data, resized = await run_in_threadpool(
            _normalize_artist_photo, bytes(data), expected_format
        )
    finally:
        await file.close()
    storage_path = None
    if audio_store.enabled():
        try:
            storage_path = await run_in_threadpool(
                storage_lifecycle.upload_bytes, user["id"], "artist-photo", jpeg_data
            )
        except (audio_store.StorageError, SQLAlchemyError) as exc:
            raise HTTPException(
                status_code=503,
                detail="Artist image storage is temporarily unavailable",
            ) from exc
    await run_in_threadpool(
        _save_artist_photo,
        user["id"],
        normalized_name,
        None if storage_path else jpeg_data,
        source="user",
        storage_path=storage_path,
        resized_for_display=resized,
    )
    return {"photo_url": "/api/artists/photo?name=" + quote(name.strip(), safe="")}


@app.delete(
    "/api/artists/photo", dependencies=[Depends(require_storage_writes_enabled)]
)
def remove_artist_photo(
    name: str = Query(min_length=1, max_length=200),
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    normalized_name = _artist_search_key(name.strip())
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Invalid artist name")
    _delete_artist_photo(user["id"], normalized_name)
    return {"photo_url": None}


@app.get("/api/config")
def public_config() -> dict:
    """Expose only frontend-safe feature flags."""
    enabled = os.environ.get("LYRICS_PROVIDER_LRCLIB", "1").strip().lower()
    return {
        "lyrics_provider_lrclib": enabled not in {"0", "false", "off", "no"},
        "google_oauth_enabled": google_oauth_service is not None,
    }


@app.get("/api/lyrics/authorize")
def authorize_lyrics_lookup(user: Annotated[User, Depends(require_api_user)]) -> Response:
    """Reuse the session and distributed limiter for the Next.js lyrics proxy."""
    if not public_config()["lyrics_provider_lrclib"]:
        raise HTTPException(status_code=403, detail="Lyrics lookup is disabled")
    try:
        allowed = request_throttle.allow(f"lyrics:{user['id']}", 60, 60)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Rate-limit service unavailable") from None
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many lyrics lookups", headers={"Retry-After": "60"})
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@app.get("/api/tracks")
def list_tracks(user=Depends(require_api_user)) -> dict:
    library = get_library(user["id"])
    tracks = library.list_tracks()
    return {"tracks": [_track_payload(track, user_id=user["id"]) for track in tracks]}


@app.get("/api/tracks/covers")
def track_covers(
    background_tasks: BackgroundTasks,
    user=Depends(require_api_user),
) -> dict:
    """Return saved covers and queue missing/generated covers through the full chain."""
    try:
        allowed = request_throttle.allow(
            f"track-cover-lookup:{user['id']}", 120, 60
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503, detail="Rate-limit service unavailable"
        ) from exc
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many cover lookups",
            headers={"Retry-After": "60"},
        )

    results: dict[str, dict[str, object]] = {}
    pending = False
    tracks = get_library(user["id"]).list_tracks()
    for track in tracks:
        missing = (
            track.cover_source in {None, "generated", "placeholder", "unknown"}
            and not track.cover_url
        )
        is_pending = False
        if missing:
            is_pending = bool(
                schedule_cover_resolution(
                    background_tasks,
                    user["id"],
                    track.id,
                    lookup_audiodb=audiodb_queue.lookup_track_cover,
                    prefer_audiodb=True,
                )
            )
        pending = pending or is_pending
        results[track.id] = {
            "cover_url": track.cover_url or f"/api/tracks/{track.id}/cover",
            "cover_source": track.cover_source,
            "status": "pending" if is_pending else "found",
            "pending": is_pending,
        }
    return {"covers": results, "pending": pending}


@app.post(
    "/api/library/upload", dependencies=[Depends(require_storage_writes_enabled)]
)
@limit_upload_processing
async def upload_track(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_UPLOAD_BYTES + MULTIPART_UPLOAD_OVERHEAD_BYTES:
                raise HTTPException(status_code=413, detail="Upload exceeds the configured size limit")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid upload size") from None
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")
    filename = os.path.basename(file.filename.replace("\\", "/"))
    filename = "".join(char for char in filename if ord(char) >= 32 and ord(char) != 127)
    suffix = os.path.splitext(filename)[1].lower()
    if (
        not filename
        or len(filename) > 512
        or suffix not in AUDIO_EXTENSIONS
        or _has_executable_upload_suffix(filename)
    ):
        raise HTTPException(status_code=400, detail="Unsupported audio filename or format")
    total_bytes = 0
    audio_path = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=suffix, delete=False
        ) as audio_file:
            audio_path = audio_file.name
            while part := await file.read(1024 * 1024):
                total_bytes += len(part)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Upload exceeds the configured size limit",
                    )
                audio_file.write(part)
        if not total_bytes:
            raise HTTPException(status_code=400, detail="Empty upload")
        library = get_library(user["id"])
        if async_uploads:
            # Use the same content parser as synchronous uploads before any
            # untrusted bytes enter durable staging storage.
            metadata = await run_in_threadpool(library._read_metadata_path, filename, audio_path)
            if metadata is None:
                raise HTTPException(status_code=400, detail="Could not read uploaded audio file")
        _, used_bytes, track_count, existing = await run_in_threadpool(
            _upload_preflight, library, audio_path
        )
        if not existing and (
            used_bytes + total_bytes > USER_QUOTA_BYTES
            or track_count >= MAX_TRACKS_PER_USER
        ):
            used_mb = used_bytes / (1024 * 1024)
            quota_mb = USER_QUOTA_BYTES / (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"Storage quota reached ({used_mb:.1f} MB of {quota_mb:.1f} MB used)",
            )
        if async_uploads:
            job_id = uuid.uuid4().hex
            await run_in_threadpool(_queue_staged_upload, job_id, user["id"], filename, audio_path)
            return {"id": job_id, "status": "processing"}
        try:
            track = await run_in_threadpool(
                library.add_upload_file,
                filename,
                audio_path,
                quota_bytes=USER_QUOTA_BYTES,
                max_tracks=MAX_TRACKS_PER_USER,
            )
        except UploadQuotaExceeded:
            used_bytes = await run_in_threadpool(library.total_bytes)
            used_mb = used_bytes / (1024 * 1024)
            quota_mb = USER_QUOTA_BYTES / (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"Storage quota reached ({used_mb:.1f} MB of {quota_mb:.1f} MB used)",
            ) from None
        except storage_lifecycle.RetainedStorageQuotaExceeded:
            raise HTTPException(status_code=413, detail="Retained storage quota reached") from None
        except storage_lifecycle.StorageWritersPaused as exc:
            raise HTTPException(
                status_code=503,
                detail="Storage changes are temporarily paused",
                headers={"Retry-After": "60"},
            ) from exc
        except audio_store.StorageError:
            log.exception("audio storage failed during upload")
            raise HTTPException(
                status_code=502, detail="Audio storage is temporarily unavailable"
            ) from None
        if track is None:
            raise HTTPException(
                status_code=400, detail="Could not read uploaded audio file"
            )
        schedule_cover_resolution(
            background_tasks,
            user["id"],
            track.id,
            lookup_audiodb=audiodb_queue.lookup_track_cover,
            prefer_audiodb=True,
        )
        return _track_payload(track, user_id=user["id"])
    finally:
        await file.close()
        if audio_path:
            try:
                os.unlink(audio_path)
            except OSError:
                log.warning("Could not remove temporary audio file %s", audio_path)


@app.get("/api/library/upload/{job_id}")
def upload_status(
    job_id: str,
    user=Depends(require_api_user),
) -> dict:
    with tenant_session(user["id"]) as session:
        job = session.scalar(select(UploadJob).where(
            UploadJob.id == job_id,
            UploadJob.user_id == user["id"],
        ))
        if not job:
            raise HTTPException(status_code=404, detail="Upload job not found")
        payload = {
            "id": job.id,
            "status": job.status,
            "error": job.error,
            "attempts": job.attempts,
        }
        if job.track_id:
            payload["track_id"] = job.track_id
            track = get_library(user["id"]).get(job.track_id)
            if track:
                payload["track"] = _track_payload(track, user_id=user["id"])
        return payload


@app.delete(
    "/api/tracks/{track_id}", dependencies=[Depends(require_storage_writes_enabled)]
)
def delete_track(
    track_id: str, user=Depends(require_api_user), _csrf=Depends(auth.verify_api_csrf)
) -> dict:
    library = get_library(user["id"])
    if not library.remove(track_id):
        raise HTTPException(status_code=404, detail="Track not found")
    return {"removed": track_id}


@app.put("/api/tracks/{track_id}/lyrics")
def save_track_lyrics(
    track_id: str,
    payload: TrackLyricsRequest,
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    lyrics = payload.lyrics.strip()
    if not lyrics:
        raise HTTPException(status_code=400, detail="Lyrics cannot be empty")
    track = get_library(user["id"]).set_custom_lyrics(track_id, lyrics)
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return {"custom_lyrics": track.custom_lyrics}


def _normalize_track_cover(
    data: bytes, expected_format: str | None = None
) -> bytes:
    if not data:
        raise HTTPException(status_code=400, detail="Empty image upload")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise HTTPException(
                    status_code=400,
                    detail="Cover must be a JPEG, PNG, or WebP image",
                )
            if expected_format is not None and image.format != expected_format:
                raise HTTPException(status_code=400, detail="Image extension does not match its content")
            width, height = image.size
            if (
                width <= 0
                or height <= 0
                or width > MAX_TRACK_COVER_DIMENSION
                or height > MAX_TRACK_COVER_DIMENSION
                or width * height > MAX_TRACK_COVER_PIXELS
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Cover dimensions exceed the configured limit",
                )
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((600, 600), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(output, format="JPEG", quality=90, optimize=True)
            return output.getvalue()
    except HTTPException:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
    ) as exc:
        raise HTTPException(status_code=400, detail="Invalid cover image") from exc


@app.get("/api/tracks/{track_id}/cover")
def track_cover(
    track_id: str, size: int = Query(default=512, ge=64, le=1024), user=Depends(require_api_user)
) -> Response:
    library = get_library(user["id"])
    if library.get(track_id) is None:
        raise HTTPException(status_code=404, detail="Track not found")
    storage_path = library.cover_storage_path(track_id)
    if storage_path:
        try:
            signed_url = audio_store.create_signed_url(
                storage_path, expires_in=7 * 24 * 60 * 60
            )
        except audio_store.StorageError as exc:
            log.exception("track cover storage URL creation failed")
            raise HTTPException(
                status_code=502, detail="Cover storage is unavailable"
            ) from exc
        return RedirectResponse(
            signed_url,
            status_code=307,
            headers={"Cache-Control": "private, max-age=86400"},
        )
    payload = library.cover_jpeg(track_id, size)
    return Response(
        content=payload,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Length": str(len(payload)),
        },
    )


@app.put(
    "/api/tracks/{track_id}/cover",
    dependencies=[Depends(require_storage_writes_enabled)],
)
@limit_upload_processing
async def upload_track_cover(
    track_id: str,
    request: Request,
    file: UploadFile = File(...),
    apply_to_album: bool = Form(False),
    replace_user_covers: bool = Form(False),
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    if replace_user_covers and not apply_to_album:
        raise HTTPException(
            status_code=400,
            detail="Confirm replacing user covers only when applying to the album",
        )
    expected_format = _image_upload_format(
        file.filename or "", STATIC_IMAGE_UPLOAD_FORMATS
    )
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_TRACK_COVER_BYTES + MULTIPART_UPLOAD_OVERHEAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Cover upload exceeds the 5 MB size limit",
                )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid upload size") from None

    data = bytearray()
    while part := await file.read(64 * 1024):
        data.extend(part)
        if len(data) > MAX_TRACK_COVER_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Cover upload exceeds the 5 MB size limit",
            )
    try:
        cover = await run_in_threadpool(
            _normalize_track_cover, bytes(data), expected_format
        )
    finally:
        await file.close()
    library = get_library(user["id"])
    if apply_to_album:
        try:
            updated_count = await run_in_threadpool(
                library.set_album_user_cover,
                track_id,
                cover,
                replace_user_covers=replace_user_covers,
            )
        except storage_lifecycle.StorageWritersPaused as exc:
            raise HTTPException(
                status_code=503,
                detail="Storage changes are temporarily paused",
                headers={"Retry-After": "60"},
            ) from exc
        except audio_store.StorageError as exc:
            log.exception("track cover storage failed")
            raise HTTPException(
                status_code=502, detail="Cover storage is unavailable"
            ) from exc
        if updated_count is None:
            raise HTTPException(status_code=404, detail="Track not found")
        if updated_count == 0:
            raise HTTPException(
                status_code=400,
                detail="This track does not have an album name",
            )
        return {"cover_source": "user", "updated_count": updated_count}
    try:
        track = await run_in_threadpool(library.set_user_cover, track_id, cover)
    except storage_lifecycle.StorageWritersPaused as exc:
        raise HTTPException(
            status_code=503,
            detail="Storage changes are temporarily paused",
            headers={"Retry-After": "60"},
        ) from exc
    except audio_store.StorageError as exc:
        log.exception("track cover storage failed")
        raise HTTPException(
            status_code=502, detail="Cover storage is unavailable"
        ) from exc
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return {"cover_source": track.cover_source, "updated_count": 1}


@app.delete(
    "/api/tracks/{track_id}/cover",
    dependencies=[Depends(require_storage_writes_enabled)],
)
async def remove_track_cover(
    track_id: str,
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    try:
        track = await run_in_threadpool(
            get_library(user["id"]).remove_user_cover, track_id
        )
    except audio_store.StorageError as exc:
        log.exception("audio storage read failed while resetting a cover")
        raise HTTPException(
            status_code=502, detail="Audio storage is unavailable"
        ) from exc
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return {"cover_source": track.cover_source}


@app.post(
    "/api/tracks/{track_id}/cover/retry",
    dependencies=[Depends(require_storage_writes_enabled)],
)
async def retry_track_cover(
    track_id: str,
    background_tasks: BackgroundTasks,
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    library = get_library(user["id"])
    track = await run_in_threadpool(library.get, track_id)
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")
    if track.cover_source in {"upload", "user"}:
        return {
            "status": "skipped",
            "cover_source": track.cover_source,
            "detail": "Owned covers are not replaced by automatic lookup",
        }
    schedule_cover_resolution(
        background_tasks,
        user["id"],
        track_id,
        force=True,
        lookup_audiodb=audiodb_queue.lookup_track_cover,
        prefer_audiodb=True,
    )
    return {"status": "queued", "cover_source": track.cover_source}


@app.patch("/api/tracks/{track_id}")
def update_track_metadata(
    track_id: str,
    payload: TrackMetadataUpdate,
    user=Depends(require_api_user),
    _csrf=Depends(auth.verify_api_csrf),
) -> dict:
    values = {
        "title": payload.title.strip(),
        "artist": payload.artist.strip(),
        "album": payload.album.strip(),
    }
    if not all(values.values()):
        raise HTTPException(status_code=422, detail="Track details cannot be empty")
    track = get_library(user["id"]).update_metadata(track_id, **values)
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return _track_payload(track, user_id=user["id"])


@app.get("/api/tracks/{track_id}/playback-lease")
def track_playback_lease(
    track_id: str, request: Request, user=Depends(require_api_user)
) -> Response:
    if not audio_security.enabled(user["id"]):
        raise HTTPException(status_code=404, detail="Not found")
    library = get_library(user["id"])
    info = library.audio_info(track_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Track not found")
    # B2 is dormant unless a separately reviewed activation injects this
    # capability. Existing Supabase tracks and lease behavior remain the default.
    b2_adapter = getattr(request.app.state, "b2_storage_adapter", None)
    if b2_adapter is not None and b2_account_enabled(user["id"]):
        b2_lease = issue_b2_track_lease(b2_adapter, track_id, request, user)
        if b2_lease is not None:
            return b2_lease
    # Renewal must never create objects, change references, or bypass a writer pause.
    if not info.storage_path:
        raise HTTPException(status_code=409, detail="Audio requires a reviewed storage migration")
    try:
        lease = audio_store.create_audio_lease(info.storage_path)
    except audio_store.StorageError:
        raise HTTPException(status_code=502, detail="Audio storage is unavailable") from None
    return JSONResponse(lease, headers={"Cache-Control": audio_security.AUDIO_CACHE_CONTROL})


@app.get("/api/tracks/{track_id}/stream")
def track_stream(
    track_id: str, request: Request, user=Depends(require_api_user)
) -> Response:
    library = get_library(user["id"])
    info = library.audio_info(track_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Track not found")
    try:
        storage_path = info.storage_path
        if storage_path is None:
            if audio_security.enabled(user["id"]):
                # The trial serves legacy bytes through authenticated Range
                # requests. Reading/renewing audio must not migrate storage.
                return _legacy_audio_response(library, track_id, request.headers.get("range"))
            try:
                storage_lifecycle.require_storage_writes_enabled()
            except storage_lifecycle.StorageWritersPaused:
                return _legacy_audio_response(
                    library, track_id, request.headers.get("range")
                )
            storage_path = library.ensure_audio_storage(track_id)
        if not storage_path:
            raise HTTPException(status_code=404, detail="Track not found")
        signed_url = (audio_store.create_audio_lease(storage_path)["url"]
                      if audio_security.enabled(user["id"]) else audio_store.create_signed_url(storage_path))
    except AudioUnavailableError:
        raise HTTPException(status_code=404, detail="Track audio not found") from None
    except audio_store.StorageError as exc:
        log.exception("audio storage migration or URL creation failed for %s", track_id)
        raise HTTPException(
            status_code=502, detail="Audio storage is unavailable"
        ) from exc
    return RedirectResponse(
        signed_url,
        status_code=302,
        headers={"Cache-Control": "private, no-store"},
    )


def _legacy_audio_response(
    library, track_id: str, range_header: str | None
) -> Response:
    try:
        audio, filename = library.audio_bytes(track_id)
    except AudioUnavailableError:
        raise HTTPException(status_code=404, detail="Track audio not found") from None
    if audio is None or filename is None:
        raise HTTPException(status_code=404, detail="Track audio not found")

    total = len(audio)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
    }
    status_code = 200
    if range_header:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if match is None or (not match.group(1) and not match.group(2)):
            raise HTTPException(
                status_code=416,
                detail="Requested audio range is not satisfiable",
                headers={"Content-Range": f"bytes */{total}"},
            )
        try:
            if not match.group(1):
                suffix_length = int(match.group(2))
                if suffix_length <= 0 or total == 0:
                    raise ValueError
                start = max(total - suffix_length, 0)
                end = total - 1
            else:
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else total - 1
                if start >= total or end < start:
                    raise ValueError
                end = min(end, total - 1)
        except ValueError:
            raise HTTPException(
                status_code=416,
                detail="Requested audio range is not satisfiable",
                headers={"Content-Range": f"bytes */{total}"},
            ) from None
        audio = audio[start : end + 1]
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        status_code = 206
    headers["Content-Length"] = str(len(audio))
    return Response(
        content=audio,
        status_code=status_code,
        media_type=audio_store.guess_content_type(filename),
        headers=headers,
    )


# B2 routes fail closed unless startup creates the explicitly configured
# capability. Invalid settings leave the existing Supabase path available.
app.include_router(
    build_b2_router(
        require_user=require_api_user,
        require_csrf=auth.verify_api_csrf,
        require_writes=require_storage_writes_enabled,
        library_factory=get_library,
    )
)
