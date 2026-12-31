"""Immutable storage operations with short SQL transactions and bounded network I/O.

Every reservation/outbox obligation commits before I/O. No operation can delete
objects. Recording retries reuse their original allocation only after verifying
provider bytes; ambiguous legacy claims remain held for reconciliation.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import audio_security
import audio_store
from storage_adapters import (
    LOCAL_NAMESPACE_ENVIRONMENT,
    LOCAL_STORAGE_BUCKET,
    LOCAL_STORAGE_ENDPOINT,
    FilesystemStorageAdapter,
    LocalObjectNotFound,
    LocalStorageConfigurationError,
    LocalStorageError,
    local_storage_selected,
    validate_database_session,
    validate_local_source,
)
from storage_auth_headers import storage_auth_headers
from storage_namespace import ManagedStorageBoundary, NamespaceBinding
from storage_providers import get_provider, require_provider

log = logging.getLogger(__name__)
NETWORK_DEADLINE_SECONDS = 60
CLOSE_DEADLINE_SECONDS = 5
CLEANUP_NETWORK_DEADLINE_SECONDS = 25
CLEANUP_CLOSE_DEADLINE_SECONDS = 2
TRANSFER_MAX_ATTEMPTS = 3
TRANSFER_RETRY_BASE_SECONDS = 0.25
TRANSFER_RETRY_MAX_SECONDS = 2
LOCK_TIMEOUT_MS = 1000
STATEMENT_TIMEOUT_MS = 5000
IDLE_TRANSACTION_TIMEOUT_MS = 70000


def tenant_session(user_id: str):
    from db import tenant_session as open_tenant_session

    return open_tenant_session(user_id)


class StorageWritersPaused(audio_store.StorageError):
    """Raised when storage-affecting writes are paused for maintenance."""


class _RetryableProviderResponse(audio_store.StorageError):
    """A provider response that can safely be retried after verification."""


class _ObjectMismatch(audio_store.StorageError):
    """Remote bytes conflict with the immutable upload reservation."""


def require_storage_writes_enabled() -> None:
    setting = os.environ.get("VERVFY_STORAGE_WRITES_PAUSED", "0").strip()
    if setting == "0":
        return
    if setting == "1":
        raise StorageWritersPaused("Storage writes are temporarily paused")
    raise StorageWritersPaused(
        "Storage writes are paused because VERVFY_STORAGE_WRITES_PAUSED must be 0 or 1"
    )


def bound_transaction(session) -> None:
    """Transaction-local USERSET limits; no role grants or persistent settings."""
    if (
        getattr(getattr(getattr(session, "bind", session), "dialect", None), "name", None)
        == "postgresql"
    ):
        session.execute(text(f"SET LOCAL lock_timeout='{LOCK_TIMEOUT_MS}ms'"))
        session.execute(text(f"SET LOCAL statement_timeout='{STATEMENT_TIMEOUT_MS}ms'"))
        session.execute(
            text(
                f"SET LOCAL idle_in_transaction_session_timeout='{IDLE_TRANSACTION_TIMEOUT_MS}ms'"
            )
        )


def configured_binding() -> NamespaceBinding:
    try:
        local_backend = local_storage_selected()
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    if local_backend:
        endpoint, bucket = LOCAL_STORAGE_ENDPOINT, LOCAL_STORAGE_BUCKET
    else:
        endpoint, _, bucket = audio_store._settings()
    try:
        ident = uuid.UUID(os.environ.get("VERVFY_STORAGE_NAMESPACE_ID", ""))
    except ValueError:
        raise audio_store.StorageError(
            "Explicit storage namespace identity required"
        ) from None
    environment = (
        LOCAL_NAMESPACE_ENVIRONMENT
        if local_backend
        else os.environ.get("VERVFY_ENVIRONMENT", "")
    )
    if not environment:
        raise audio_store.StorageError(
            "Explicit storage namespace environment required"
        )
    return NamespaceBinding(ident, environment, endpoint, bucket)


def validate_local_session(session) -> None:
    try:
        if local_storage_selected():
            validate_database_session(session.bind)
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None


def _validate(session, path: str, *, legacy_read=False):
    if session.bind.dialect.name != "postgresql":
        raise audio_store.StorageError(
            "Managed storage requires PostgreSQL lifecycle guards"
        )
    validate_local_session(session)
    bound_transaction(session)
    binding = configured_binding()
    if legacy_read and not path.startswith("v2/"):
        session.execute(
            text(
                "SELECT vervfy_storage.validate_namespace(:id,:env,:endpoint,:bucket)"
            ),
            {
                "id": binding.namespace_id,
                "env": binding.environment,
                "endpoint": binding.endpoint,
                "bucket": binding.bucket,
            },
        )
    else:
        ManagedStorageBoundary(session.connection(), binding).validate(path)
    return binding


def _binding(user_id, path, *, legacy_read=False):
    with tenant_session(user_id) as session:
        return _validate(session, path, legacy_read=legacy_read)


def _client(
    binding, *, verification_only=False, timeout=None, api_key=None,
    authorization_token=None,
):
    require_provider(binding.provider_id)
    try:
        if local_storage_selected():
            raise audio_store.StorageError(
                "Local filesystem storage must not use a Supabase client"
            )
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    if not verification_only:
        audio_store.require_supabase_storage_available()
    endpoint, configured_key, bucket = audio_store._settings()
    key = api_key or configured_key
    if (endpoint, bucket) != (binding.endpoint, binding.bucket) or not key:
        raise audio_store.StorageError(
            "Storage settings changed after namespace validation"
        )
    headers = {
        **storage_auth_headers(key),
        "Accept-Encoding": "identity",
    }
    if authorization_token is not None:
        if not isinstance(authorization_token, str) or not authorization_token.strip():
            raise audio_store.StorageError("Invalid Storage authorization token")
        headers["Authorization"] = "Bearer " + authorization_token
    return httpx.AsyncClient(
        base_url=binding.endpoint + "/storage/v1",
        headers=headers,
        timeout=timeout or httpx.Timeout(connect=5, read=10, write=10, pool=5),
        transport=audio_store._transport,
        follow_redirects=False,
    )


@asynccontextmanager
async def _network(binding, *, verification_only=False):
    client = _client(binding, verification_only=verification_only)
    try:
        # Covers DNS/connect, upload, response headers/body and byte verification;
        # unlike an inactivity timeout this also cancels a slow trickle response.
        async with asyncio.timeout(NETWORK_DEADLINE_SECONDS):
            yield client
    finally:
        async with asyncio.timeout(CLOSE_DEADLINE_SECONDS):
            await client.aclose()


def _run(factory):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise audio_store.StorageError(
            "Synchronous storage operations require a worker thread"
        )
    try:
        return asyncio.run(factory())
    except (TimeoutError, httpx.TimeoutException):
        raise audio_store.StorageError(
            "Storage operation exceeded its bounded deadline"
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
        # Never retain provider messages/URLs or credential-bearing exception chains.
        raise audio_store.StorageError(
            f"Storage operation failed ({type(exc).__name__})"
        ) from None



@asynccontextmanager
async def _cleanup_network(binding, *, api_key=None, authorization_token=None):
    """Bound provider deletion and verification to leave room inside the 60s SQL lease."""
    client = _client(
        binding,
        verification_only=True,
        timeout=httpx.Timeout(connect=2, read=4, write=4, pool=2),
        api_key=api_key,
        authorization_token=authorization_token,
    )
    try:
        async with asyncio.timeout(CLEANUP_NETWORK_DEADLINE_SECONDS):
            yield client
    finally:
        async with asyncio.timeout(CLEANUP_CLOSE_DEADLINE_SECONDS):
            await client.aclose()


def _cleanup_object_url(binding):
    return (
        "/object/"
        + quote(binding.bucket, safe="")
    )


async def _remote_object_absent(client, binding, path):
    response = await client.head(_url(binding, path))
    if response.status_code == 200:
        return False
    if response.status_code == 404:
        return True
    if response.status_code == 400:
        # Supabase uses HTTP 400 for its structured not_found response, but
        # other 400s (bad request, invalid object URL) must fail closed.
        try:
            payload = json.loads(await response.aread())
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {}
        if (
            isinstance(payload, dict)
            and payload.get("statusCode") in {"404", 404}
            and payload.get("error") == "not_found"
        ):
            return True
        raise audio_store.StorageError("Storage absence verification failed")
    if _transient_provider_status(response.status_code):
        raise _RetryableProviderResponse("Temporary storage provider response")
    raise audio_store.StorageError("Storage absence verification failed")


async def _delete_and_verify(
    binding, path, *, api_key=None, authorization_token=None
):
    async with _cleanup_network(
        binding, api_key=api_key, authorization_token=authorization_token
    ) as client:
        if await _remote_object_absent(client, binding, path):
            return

        delete_error = None
        try:
            response = await client.request(
                "DELETE",
                _cleanup_object_url(binding),
                json={"prefixes": [path]},
            )
            if response.status_code >= 300 and not _transient_provider_status(
                response.status_code
            ):
                # Still verify: a response can be ambiguous after the server acts.
                delete_error = audio_store.StorageError(
                    "Storage deletion was not accepted"
                )
            elif response.status_code >= 300:
                delete_error = _RetryableProviderResponse(
                    "Temporary storage provider response"
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            # The provider may have completed the delete before the connection failed.
            delete_error = exc

        absent = await _remote_object_absent(client, binding, path)
        if absent:
            return
        if delete_error is not None:
            raise delete_error
        raise audio_store.StorageError(
            "Storage object remains after deletion verification"
        )


class SupabaseCleanupAuth:
    """Obtain a short-lived, allowlisted Auth JWT without the project signing secret."""

    def __init__(self, binding, *, api_key, email, password, user_id):
        self.binding = binding
        self.api_key = api_key
        if not isinstance(email, str) or not email.strip():
            raise audio_store.StorageError("Cleanup Auth email is required")
        if not isinstance(password, str) or not password:
            raise audio_store.StorageError("Cleanup Auth password is required")
        self.email = email
        self.password = password
        try:
            self.user_id = str(uuid.UUID(str(user_id)))
        except (TypeError, ValueError, AttributeError):
            raise audio_store.StorageError(
                "Cleanup Auth user identity is invalid"
            ) from None
        self._lock = threading.Lock()
        self._token = None
        self._expires_at = 0

    def get_access_token(self):
        now = time.time()
        with self._lock:
            if self._token and self._expires_at > now + 90:
                return self._token
            try:
                with httpx.Client(
                    base_url=self.binding.endpoint,
                    headers={"apikey": self.api_key},
                    timeout=httpx.Timeout(connect=5, read=8, write=5, pool=2),
                    follow_redirects=False,
                ) as client:
                    response = client.post(
                        "/auth/v1/token?grant_type=password",
                        json={"email": self.email, "password": self.password},
                    )
                if response.status_code != 200:
                    raise ValueError("Auth rejected cleanup login")
                payload = response.json()
                token = payload["access_token"]
                if not isinstance(token, str):
                    raise ValueError("Invalid access token")
                parts = token.split(".")
                if len(parts) != 3:
                    raise ValueError("Invalid access token")
                claims = json.loads(
                    base64.urlsafe_b64decode(
                        parts[1] + "=" * (-len(parts[1]) % 4)
                    )
                )
                if not isinstance(claims, dict):
                    raise ValueError("Invalid access token claims")
                expiry = claims.get("exp")
                if (
                    claims.get("role") != "authenticated"
                    or claims.get("user_role") != "storage_cleanup_worker"
                    or claims.get("sub") != self.user_id
                    or claims.get("is_anonymous") is not False
                    or not isinstance(expiry, (int, float))
                    or expiry <= time.time() + 30
                ):
                    raise ValueError("Cleanup Auth token claims are not authorized")
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                json.JSONDecodeError,
            ):
                raise audio_store.StorageError(
                    "Supabase did not issue the allowlisted cleanup identity"
                ) from None
            self._token = token
            self._expires_at = float(expiry)
            return self._token


class SupabaseStorageDeletionAdapter:
    """Exact-path Supabase deleter using a restricted, Auth-issued service identity."""

    def __init__(
        self, binding, *, api_key=None, auth_email=None, auth_password=None,
        auth_user_id=None, token_provider=None,
    ):
        require_provider(binding.provider_id)
        if not isinstance(api_key, str) or not api_key.strip():
            raise audio_store.StorageError(
                "A non-privileged Supabase project API key is required"
            )
        if api_key.startswith("sb_secret_"):
            raise audio_store.StorageError(
                "Supabase secret keys must never be used for scoped cleanup"
            )
        self.binding = binding
        self.api_key = api_key
        self.token_provider = token_provider or SupabaseCleanupAuth(
            binding,
            api_key=api_key,
            email=auth_email,
            password=auth_password,
            user_id=auth_user_id,
        )
        if not callable(getattr(self.token_provider, "get_access_token", None)):
            raise audio_store.StorageError("A cleanup Auth token provider is required")

    def prepare(self) -> None:
        """Obtain a valid Auth token before the worker leases a cleanup job."""
        self.token_provider.get_access_token()

    def delete_if_present(self, path: str) -> None:
        namespace = re.escape(str(self.binding.namespace_id))
        pattern = (
            rf"v2/{namespace}/[A-Za-z0-9_-]{{1,32}}/"
            r"(?:audio|track-cover|album-cover|artist-photo|staged-audio)/"
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
            r"[0-9a-f]{12}\.[a-z0-9]{1,5}"
        )
        if not isinstance(path, str) or re.fullmatch(pattern, path) is None:
            raise audio_store.StorageError(
                "Invalid managed storage object identity"
            )
        authorization_token = self.token_provider.get_access_token()
        _run(lambda: _delete_and_verify(
            self.binding, path, api_key=self.api_key,
            authorization_token=authorization_token,
        ))

def _url(binding, path, *, read=False):
    return (
        ("/object/authenticated/" if read else "/object/")
        + quote(binding.bucket, safe="")
        + "/"
        + quote(path, safe="/")
    )


@dataclass(frozen=True)
class Reservation:
    object_id: uuid.UUID
    path: str
    token: uuid.UUID
    reused: bool = False


@dataclass(frozen=True)
class RecordingReservation:
    object_id: uuid.UUID
    path: str | None
    token: uuid.UUID | None
    lease_token: uuid.UUID
    provider_id: str
    size: int
    digest: str
    content_type: str


def _advance(user_id, reservation, state):
    with tenant_session(user_id) as session:
        validate_local_session(session)
        bound_transaction(session)
        session.execute(
            text("SELECT vervfy_storage.advance_upload(:id,:token,:state)"),
            {"id": reservation.object_id, "token": reservation.token, "state": state},
        )
        session.commit()


class RetainedStorageQuotaExceeded(audio_store.StorageError):
    """A committed retained-byte ceiling prevents another allocation."""


RECORDING_CLAIM_HELD_MESSAGE = (
    "Recording upload requires reconciliation"
)


class RecordingClaimHeld(audio_store.StorageError):
    """A legacy recording claim must be reconciled before another upload."""


def begin_recording_upload(
    user_id,
    content_id,
    title,
    artist,
    duration,
    provider_id,
    file_path,
    content_type,
    extension,
):
    """Atomically claim and bind one immutable provider allocation."""
    require_storage_writes_enabled()
    size = os.path.getsize(file_path)
    digest = _digest(file_path).hex()
    if not re.fullmatch(r"[a-f0-9]{64}", content_id):
        raise audio_store.StorageError("Invalid recording identity")
    try:
        with tenant_session(user_id) as session:
            if session.bind.dialect.name != "postgresql":
                raise audio_store.StorageError(
                    "Recording upload recovery requires PostgreSQL"
                )
            validate_local_session(session)
            bound_transaction(session)
            row = session.execute(
                text("""
                    SELECT * FROM vervfy_storage.begin_recording_upload(
                        :content,:title,:artist,:duration,:provider,:size,:digest,
                        :content_type,:extension,:limit
                    )
                """),
                {
                    "content": content_id,
                    "title": title,
                    "artist": artist,
                    "duration": duration,
                    "provider": provider_id,
                    "size": size,
                    "digest": digest,
                    "content_type": content_type,
                    "extension": extension,
                    "limit": min(
                        int(os.environ.get("VERVFY_USER_QUOTA_MB", "1024")), 1024
                    )
                    * 1024
                    * 1024,
                },
            ).one()
            if provider_id == "supabase":
                session.execute(
                    text(
                        "SELECT vervfy_storage.bind_upload_digest(:object,:token,:digest)"
                    ),
                    {
                        "object": row.object_id,
                        "token": row.reservation_token,
                        "digest": digest,
                    },
                )
                _validate(session, row.object_path)
            elif provider_id != "b2":
                raise audio_store.StorageError("Unsupported recording provider")
            session.commit()
        return RecordingReservation(
            row.object_id,
            row.object_path,
            row.reservation_token,
            row.lease_token,
            row.provider_id,
            size,
            digest,
            content_type,
        )
    except SQLAlchemyError as exc:
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
        if state == "23505":
            raise audio_store.StorageError("Duplicate recording") from None
        if state == "55P03":
            raise audio_store.StorageError(
                "Recording upload is already in progress"
            ) from None
        if (
            state == "55000"
            and getattr(
                getattr(getattr(exc, "orig", None), "diag", None),
                "message_primary",
                "",
            )
            == "Legacy recording claim requires reconciliation"
        ):
            raise RecordingClaimHeld(RECORDING_CLAIM_HELD_MESSAGE) from None
        if state in {"55000", "42501"}:
            raise audio_store.StorageError(
                "Recording upload requires reconciliation"
            ) from None
        raise audio_store.StorageError("Recording upload reservation failed") from None


def _recording_transition(user_id, content_id, lease_token, function):
    with tenant_session(user_id) as session:
        validate_local_session(session)
        bound_transaction(session)
        session.execute(
            text(f"SELECT vervfy_storage.{function}(:content,:lease)"),
            {"content": content_id, "lease": lease_token},
        )
        session.commit()


def _prepare_recording_storage(user_id, content_id, lease_token):
    _recording_transition(
        user_id, content_id, lease_token, "prepare_recording_upload"
    )


def prepare_recording_upload(user_id, content_id, lease_token):
    _prepare_recording_storage(user_id, content_id, lease_token)


def _complete_recording_storage(user_id, content_id, lease_token):
    _recording_transition(
        user_id, content_id, lease_token, "complete_recording_storage"
    )


def complete_recording_storage(user_id, content_id, lease_token):
    _complete_recording_storage(user_id, content_id, lease_token)


def release_recording_upload(user_id, content_id, lease_token):
    try:
        _recording_transition(
            user_id, content_id, lease_token, "release_recording_upload"
        )
    except Exception:
        log.exception("Could not release recording upload lease")


def finalize_recording_upload(session, content_id, lease_token):
    session.execute(
        text("SELECT vervfy_storage.finalize_recording_upload(:content,:lease)"),
        {"content": content_id, "lease": lease_token},
    )


def _reserve(user_id, kind, extension, size, expected_digest):
    try:
        local_storage_selected()
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    try:
        with tenant_session(user_id) as session:
            if session.bind.dialect.name != "postgresql":
                raise audio_store.StorageError("Managed storage requires PostgreSQL")
            validate_local_session(session)
            bound_transaction(session)
            row = session.execute(
                text(
                    "SELECT * FROM vervfy_storage.reserve_sized_upload_object(:kind,:ext,:size,:digest,:limit)"
                ),
                {
                    "kind": kind,
                    "ext": extension,
                    "size": size,
                    "digest": expected_digest.hex(),
                    "limit": min(int(os.environ.get("VERVFY_USER_QUOTA_MB", "1024")), 1024)
                    * 1024
                    * 1024,
                },
            ).one()
            obj = Reservation(row.object_id, row.object_path, row.upload_token)
            _validate(session, obj.path)
            session.execute(
                text("SELECT vervfy_storage.request_cleanup(:id)"),
                {"id": obj.object_id},
            )
            session.commit()
            return obj
    except SQLAlchemyError as exc:
        if getattr(getattr(exc, "orig", None), "sqlstate", None) == "54000":
            raise RetainedStorageQuotaExceeded(
                "Retained storage quota reached"
            ) from None
        raise audio_store.StorageError("Storage reservation is unavailable") from None


def _reuse_abandoned_reservation(user_id, kind, extension, size, expected_digest):
    try:
        with tenant_session(user_id) as session:
            validate_local_session(session)
            bound_transaction(session)
            row = session.execute(
                text("""
                    SELECT * FROM vervfy_storage.reuse_upload_reservation(
                        :kind,:ext,:size,:digest
                    )
                """),
                {
                    "kind": kind,
                    "ext": extension,
                    "size": size,
                    "digest": expected_digest.hex(),
                },
            ).one_or_none()
            if row is None:
                session.commit()
                return None
            _validate(session, row.object_path)
            session.commit()
        return Reservation(row.object_id, row.object_path, row.upload_token, True)
    except SQLAlchemyError:
        raise audio_store.StorageError(
            "Storage reconciliation is unavailable"
        ) from None


def _mark_upload_mismatch(user_id, reservation):
    with tenant_session(user_id) as session:
        validate_local_session(session)
        bound_transaction(session)
        session.execute(
            text("SELECT vervfy_storage.mark_upload_mismatch(:object,:token)"),
            {"object": reservation.object_id, "token": reservation.token},
        )
        session.commit()


def retained_bytes(user_id):
    """Committed charges include failed/retired allocations, never auto-refunded."""
    with tenant_session(user_id) as session:
        if session.bind.dialect.name != "postgresql":
            raise audio_store.StorageError("Managed storage requires PostgreSQL")
        validate_local_session(session)
        bound_transaction(session)
        return _read_retained_bytes(session)


def retained_bytes_for_session(user_id, session):
    """Read retained usage in an already-bound tenant transaction."""
    if session.info.get("tenant_id") != user_id or not session.in_transaction():
        raise RuntimeError("Retained usage requires the matching tenant transaction")
    if session.bind.dialect.name != "postgresql":
        raise audio_store.StorageError("Managed storage requires PostgreSQL")
    validate_local_session(session)
    return _read_retained_bytes(session)


def _read_retained_bytes(session):
    return session.execute(
        text("SELECT vervfy_storage.retained_bytes()")
    ).scalar_one()


def _digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(64 * 1024):
            digest.update(chunk)
    return digest.digest()


async def _transfer(binding, path, source, content_type, size, expected_digest):
    try:
        source_position = source.tell()
    except (AttributeError, OSError):
        source_position = None

    for attempt in range(TRANSFER_MAX_ATTEMPTS):
        try:
            if attempt:
                if source_position is None:
                    break
                source.seek(source_position)
            await _transfer_once(
                binding, path, source, content_type, size, expected_digest
            )
            return
        except (
            _RetryableProviderResponse,
            httpx.TransportError,
            TimeoutError,
        ):
            if attempt + 1 >= TRANSFER_MAX_ATTEMPTS or source_position is None:
                break
            await _retry_transfer(attempt)

    # A timed-out create-only POST may have completed remotely. Verify once more
    # before reporting failure; mismatched bytes remain quarantined, never deleted.
    try:
        if await _verify_remote_object(binding, path, size, expected_digest):
            return
    except (_RetryableProviderResponse, httpx.TransportError, TimeoutError):
        pass
    raise audio_store.StorageError("Temporary storage provider failure") from None


async def _retry_transfer(attempt: int) -> None:
    ceiling = min(
        TRANSFER_RETRY_MAX_SECONDS,
        TRANSFER_RETRY_BASE_SECONDS * 2**attempt,
    )
    await asyncio.sleep(random.uniform(ceiling / 2, ceiling))


async def _transfer_once(binding, path, source, content_type, size, expected_digest):
    async def chunks():
        while chunk := source.read(64 * 1024):
            # Local file access is deliberately outside the network guarantee;
            # this checkpoint makes network/body cancellation cooperative.
            await asyncio.sleep(0)
            yield chunk

    if await _verify_remote_object(binding, path, size, expected_digest):
        return
    upload_confirmed = False
    async with _network(binding) as client, client.stream(
        "POST",
        _url(binding, path),
        content=chunks(),
        headers={
            "Content-Type": content_type,
            "Content-Length": str(size),
            "x-upsert": "false",
            "Cache-Control": audio_security.upload_cache_control(path),
        },
    ) as response:
        upload_confirmed = response.status_code < 300
    if not upload_confirmed and await _verify_remote_object(
        binding, path, size, expected_digest
    ):
        return
    if not upload_confirmed:
        if _transient_provider_status(response.status_code):
            raise _RetryableProviderResponse("Temporary storage provider response")
        raise audio_store.StorageError("Create-only upload was not confirmed")
    if not await _verify_remote_object(binding, path, size, expected_digest):
        raise audio_store.StorageError("Storage verification failed")


def _transient_provider_status(status_code: int) -> bool:
    return status_code in {408, 425, 429} or status_code >= 500


async def _verify_remote_object(binding, path, size, expected_digest):
    async with _network(binding, verification_only=True) as client, client.stream(
        "GET", _url(binding, path, read=True)
    ) as response:
        if response.status_code in {404}:
            return False
        if response.status_code == 400:
            body = await response.aread()
            try:
                error = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                error = {}
            if (
                isinstance(error, dict)
                and error.get("statusCode") in {"404", 404}
                and error.get("error") == "not_found"
            ):
                return False
        if _transient_provider_status(response.status_code):
            raise _RetryableProviderResponse("Temporary storage provider response")
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise audio_store.StorageError("Storage verification failed")
        digest = hashlib.sha256()
        count = 0
        async for chunk in response.aiter_bytes():
            count += len(chunk)
            if count > size:
                raise _ObjectMismatch(
                    "Storage verification size mismatch"
                )
            digest.update(chunk)
    if count != size or digest.digest() != expected_digest:
        raise _ObjectMismatch("Storage verification digest mismatch")
    return True


def _reconcile_supabase_object(binding, path, size, expected_digest):
    """Confirm exact bytes after an ambiguous write without deleting mismatches."""
    try:
        verified = _run(
            lambda: _verify_remote_object(
                binding, path, size, expected_digest
            )
        )
        return "verified" if verified else "absent"
    except _ObjectMismatch:
        return "mismatch"
    except audio_store.StorageError:
        return "unavailable"


def upload_recording_file(user_id, content_id, reservation, file_path):
    """Verify an existing allocation before create-only upload or reuse."""
    require_storage_writes_enabled()
    if reservation.provider_id != "supabase" or not reservation.path or not reservation.token:
        raise audio_store.StorageError("Supabase recording allocation is invalid")
    try:
        local_backend = local_storage_selected()
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    try:
        _prepare_recording_storage(user_id, content_id, reservation.lease_token)
        if local_backend:
            try:
                validate_local_source(file_path)
                adapter = FilesystemStorageAdapter.from_environment()
                try:
                    adapter.verify(
                        reservation.path,
                        reservation.size,
                        bytes.fromhex(reservation.digest),
                    )
                except LocalObjectNotFound:
                    with open(file_path, "rb") as source:
                        adapter.upload_file(
                            reservation.path,
                            source,
                            reservation.size,
                            bytes.fromhex(reservation.digest),
                        )
                    adapter.verify(
                        reservation.path,
                        reservation.size,
                        bytes.fromhex(reservation.digest),
                    )
            except LocalStorageError as exc:
                raise audio_store.StorageError(str(exc)) from None
        else:
            binding = _binding(user_id, reservation.path)
            with open(file_path, "rb") as source:
                get_provider(binding.provider_id).upload_verified(
                    binding,
                    reservation.path,
                    source,
                    reservation.content_type,
                    reservation.size,
                    bytes.fromhex(reservation.digest),
                )
        _complete_recording_storage(user_id, content_id, reservation.lease_token)
        return reservation.path
    except Exception as exc:
        if not local_backend:
            try:
                _prepare_recording_storage(
                    user_id, content_id, reservation.lease_token
                )
                binding = _binding(user_id, reservation.path)
                result = _reconcile_supabase_object(
                    binding,
                    reservation.path,
                    reservation.size,
                    bytes.fromhex(reservation.digest),
                )
                if result == "verified":
                    _complete_recording_storage(
                        user_id, content_id, reservation.lease_token
                    )
                    return reservation.path
                if result == "mismatch":
                    _mark_upload_mismatch(user_id, reservation)
            except Exception:  # noqa: BLE001 - reconciliation must retain allocations on uncertainty
                log.info(
                    "Recording allocation could not be reconciled; retaining it"
                )
        try:
            _recording_transition(
                user_id,
                content_id,
                reservation.lease_token,
                "release_recording_upload",
            )
        except Exception:
            log.exception("Could not persist failed recording upload state")
        log.warning(
            "Recording storage upload failed after reconciliation",
            extra={
                "event": "storage_upload_failed",
                "component": "storage",
                "operation": "recording_upload",
                "storage_kind": "recording",
                "error_type": type(exc).__name__,
            },
        )
        raise
    except BaseException:
        try:
            _recording_transition(
                user_id,
                content_id,
                reservation.lease_token,
                "release_recording_upload",
            )
        except Exception:
            log.exception("Could not persist failed recording upload state")
        raise


def upload_file(user_id, kind, file_path, content_type, extension):
    require_storage_writes_enabled()
    try:
        local_backend = local_storage_selected()
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    if not local_backend:
        # Fail before creating a retained-byte reservation when Supabase is
        # known to be unavailable. B2 has its own independent admission path.
        audio_store.require_supabase_storage_available()
    if not re.fullmatch(r"[a-z0-9]{1,5}", extension):
        raise audio_store.StorageError("Invalid storage extension")
    if local_backend:
        try:
            validate_local_source(file_path)
        except LocalStorageError as exc:
            raise audio_store.StorageError(str(exc)) from None
    size = os.path.getsize(file_path)
    expected_digest = _digest(file_path)
    obj = _reuse_abandoned_reservation(
        user_id, kind, extension, size, expected_digest
    )
    if obj is None:
        obj = _reserve(user_id, kind, extension, size, expected_digest)
    binding = None
    try:
        if not obj.reused:
            _advance(user_id, obj, "uploading")
        # Binding is immutable in SQL; close validation transaction before I/O.
        # Both requests use one captured, validated endpoint/bucket/client.
        binding = _binding(user_id, obj.path)
        with open(file_path, "rb") as source:
            if local_backend:
                try:
                    FilesystemStorageAdapter.from_environment().upload_file(
                        obj.path, source, size, expected_digest
                    )
                except LocalStorageError as exc:
                    raise audio_store.StorageError(str(exc)) from None
            else:
                get_provider(binding.provider_id).upload_verified(
                    binding, obj.path, source, content_type, size, expected_digest
                )
        _advance(user_id, obj, "ready")
        return obj.path
    except Exception as exc:
        quarantined = False
        if not local_backend and binding is not None:
            try:
                result = _reconcile_supabase_object(
                    binding, obj.path, size, expected_digest
                )
                if result == "verified":
                    _advance(user_id, obj, "ready")
                    return obj.path
                if result == "mismatch":
                    _mark_upload_mismatch(user_id, obj)
                    quarantined = True
            except Exception:  # noqa: BLE001 - reconciliation must retain allocations on uncertainty
                log.info(
                    "Storage allocation %s could not be reconciled; retaining it",
                    obj.object_id,
                )
        if not quarantined:
            try:
                _advance(user_id, obj, "hold")
            except Exception:
                log.exception(
                    "Could not persist upload hold for reservation %s",
                    obj.object_id,
                )
        log.warning(
            "Storage upload failed after reconciliation",
            extra={
                "event": "storage_upload_failed",
                "component": "storage",
                "operation": "upload",
                "storage_kind": kind,
                "error_type": type(exc).__name__,
            },
        )
        raise
    except BaseException:
        try:
            _advance(user_id, obj, "hold")
        except Exception:
            log.exception(
                "Could not persist upload hold for reservation %s", obj.object_id
            )
        raise


def upload_bytes(user_id, kind, data, content_type="image/jpeg", extension="jpg"):
    require_storage_writes_enabled()
    with tempfile.NamedTemporaryFile(suffix="." + extension) as source:
        source.write(data)
        source.flush()
        return upload_file(user_id, kind, source.name, content_type, extension)


async def _download(binding, path, target, max_bytes):
    count = 0
    async with (
        _network(binding) as client,
        client.stream("GET", _url(binding, path, read=True)) as response,
    ):
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise audio_store.StorageError("Staged upload unavailable")
        async for chunk in response.aiter_bytes():
            count += len(chunk)
            if count > max_bytes:
                raise audio_store.StorageError("Staged upload exceeds size limit")
            target.write(chunk)
    if not count:
        raise audio_store.StorageError("Staged upload is empty")
    return count


def download_staged(session, path, destination, max_bytes):
    """The source job-row lock stays pinned during this bounded source read."""
    try:
        local_backend = local_storage_selected()
    except LocalStorageConfigurationError as exc:
        raise audio_store.StorageError(str(exc)) from None
    binding = _validate(session, path, legacy_read=True)
    if local_backend:
        try:
            return FilesystemStorageAdapter.from_environment().download_to_file(
                path, destination, max_bytes
            )
        except LocalStorageError as exc:
            raise audio_store.StorageError(str(exc)) from None
    with open(destination, "wb") as target:
        return get_provider(binding.provider_id).download_to_file(
            binding, path, target, max_bytes
        )


async def _bucket_private(binding):
    data = bytearray()
    async with (
        _network(binding, verification_only=True) as client,
        client.stream("GET", "/bucket/" + quote(binding.bucket, safe="")) as response,
    ):
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise audio_store.StorageError("Bucket privacy verification failed")
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > 65536:
                raise audio_store.StorageError("Bucket metadata exceeds size limit")
    payload = json.loads(data)
    return isinstance(payload, dict) and payload.get("public") is False


def require_private_bucket():
    binding = _binding("namespace-preflight", "binding-preflight", legacy_read=True)
    try:
        if local_storage_selected():
            return FilesystemStorageAdapter.from_environment().is_private()
    except (LocalStorageConfigurationError, LocalStorageError) as exc:
        raise audio_store.StorageError(str(exc)) from None
    return _run(lambda: _bucket_private(binding))
