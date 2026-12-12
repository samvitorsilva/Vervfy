"""Immutable storage operations with short SQL transactions and bounded network I/O.

Every reservation/outbox obligation commits before I/O. No operation can delete
objects. Recording retries reuse their original allocation only after verifying
provider bytes; ambiguous legacy claims remain held for reconciliation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import audio_security
import audio_store
from db import tenant_session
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
LOCK_TIMEOUT_MS = 1000
STATEMENT_TIMEOUT_MS = 5000
IDLE_TRANSACTION_TIMEOUT_MS = 70000


class StorageWritersPaused(audio_store.StorageError):
    """Raised when storage-affecting writes are paused for maintenance."""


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


def _client(binding, *, verification_only=False):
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
    endpoint, key, bucket = audio_store._settings()
    if (endpoint, bucket) != (binding.endpoint, binding.bucket) or not key:
        raise audio_store.StorageError(
            "Storage settings changed after namespace validation"
        )
    return httpx.AsyncClient(
        base_url=binding.endpoint + "/storage/v1",
        headers={
            **storage_auth_headers(key),
            "Accept-Encoding": "identity",
        },
        timeout=httpx.Timeout(connect=5, read=10, write=10, pool=5),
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
                _validate(session, row.object_path)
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


def _reserve(user_id, kind, extension, size):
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
                    "SELECT * FROM vervfy_storage.reserve_sized_object(:kind,:ext,:size,:limit)"
                ),
                {
                    "kind": kind,
                    "ext": extension,
                    "size": size,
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


def retained_bytes(user_id):
    """Committed charges include failed/retired allocations, never auto-refunded."""
    with tenant_session(user_id) as session:
        if session.bind.dialect.name != "postgresql":
            raise audio_store.StorageError("Managed storage requires PostgreSQL")
        validate_local_session(session)
        bound_transaction(session)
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
        raise audio_store.StorageError("Create-only upload was not confirmed")
    if not await _verify_remote_object(binding, path, size, expected_digest):
        raise audio_store.StorageError("Storage verification failed")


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
                raise audio_store.StorageError(
                    "Storage verification size mismatch"
                )
            digest.update(chunk)
    if count != size or digest.digest() != expected_digest:
        raise audio_store.StorageError("Storage verification digest mismatch")
    return True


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
    obj = _reserve(user_id, kind, extension, size)
    try:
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
