"""Provider-neutral managed I/O contract. No deletion operation is exposed.

Only Supabase is registered. The disposable filesystem adapter remains behind
its existing independent local-test guards and is not a deployable provider.
"""

from __future__ import annotations

from enum import StrEnum
from typing import BinaryIO, Protocol

import audio_store


class ProviderId(StrEnum):
    SUPABASE = "supabase"


def require_provider(provider_id: str) -> ProviderId:
    if provider_id != ProviderId.SUPABASE:
        raise audio_store.StorageError("Storage provider is disabled")
    return ProviderId.SUPABASE


class StorageProvider(Protocol):
    @property
    def provider_id(self) -> ProviderId: ...

    def upload_verified(
        self,
        binding,
        path: str,
        source: BinaryIO,
        content_type: str,
        size: int,
        expected_digest: bytes,
    ) -> None: ...

    def download_to_file(
        self,
        binding,
        path: str,
        target: BinaryIO,
        max_bytes: int,
    ) -> int: ...


class SupabaseStorageProvider:
    @property
    def provider_id(self) -> ProviderId:
        return ProviderId.SUPABASE

    def upload_verified(
        self, binding, path, source, content_type, size, expected_digest
    ):
        import storage_lifecycle as lifecycle

        require_provider(binding.provider_id)
        lifecycle._run(
            lambda: lifecycle._transfer(
                binding, path, source, content_type, size, expected_digest
            )
        )

    def download_to_file(self, binding, path, target, max_bytes):
        import storage_lifecycle as lifecycle

        require_provider(binding.provider_id)
        return lifecycle._run(
            lambda: lifecycle._download(binding, path, target, max_bytes)
        )


def get_provider(provider_id: str = ProviderId.SUPABASE) -> StorageProvider:
    require_provider(provider_id)
    return SupabaseStorageProvider()
