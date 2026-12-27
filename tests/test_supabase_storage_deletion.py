import base64
import json
import time
import uuid

import httpx
import pytest

import audio_store
import storage_lifecycle
from storage_namespace import NamespaceBinding


NAMESPACE = uuid.UUID("12345678-1234-4234-8234-123456789abc")
PATH = (
    f"v2/{NAMESPACE}/nate/audio/"
    "abcdefab-cdef-4abc-8def-abcdefabcdef.mp3"
)


class FakeCleanupAuth:
    def get_access_token(self):
        return "header.payload.signature"


def _adapter(monkeypatch, handler):
    binding = NamespaceBinding(
        namespace_id=NAMESPACE,
        environment="production",
        endpoint="https://project.supabase.co",
        bucket="songs",
    )
    transport = httpx.MockTransport(handler)

    client_options = []

    def client(_binding, *, verification_only=False, timeout=None, api_key=None, authorization_token=None):
        client_options.append({"verification_only": verification_only, "timeout": timeout, "api_key": api_key, "authorization_token": authorization_token})
        return httpx.AsyncClient(
            base_url=_binding.endpoint + "/storage/v1",
            headers={
                "apikey": api_key,
                "Authorization": "Bearer " + authorization_token,
            },
            transport=transport,
        )

    monkeypatch.setattr(storage_lifecycle, "_client", client)
    adapter = storage_lifecycle.SupabaseStorageDeletionAdapter(
        binding, api_key="sb_publishable_test", token_provider=FakeCleanupAuth()
    )
    adapter._test_client_options = client_options
    return adapter


def test_deletes_only_exact_path_and_verifies_absence(monkeypatch):
    requests = []
    head_count = 0

    def handler(request):
        nonlocal head_count
        requests.append(request)
        assert request.headers["apikey"] == "sb_publishable_test"
        assert request.headers["authorization"] == "Bearer header.payload.signature"
        if request.method == "HEAD":
            head_count += 1
            assert request.url.path == f"/storage/v1/object/songs/{PATH}"
            return httpx.Response(200 if head_count == 1 else 404)
        assert request.method == "DELETE"
        assert request.url.path == "/storage/v1/object/songs"
        assert request.read() == (
            '{"prefixes":["' + PATH + '"]}'
        ).encode()
        return httpx.Response(200, json=[])

    adapter = _adapter(monkeypatch, handler)
    adapter.delete_if_present(PATH)

    assert adapter._test_client_options[0]["verification_only"] is True
    assert adapter._test_client_options[0]["timeout"] is not None
    assert adapter._test_client_options[0]["api_key"] == "sb_publishable_test"
    assert adapter._test_client_options[0]["authorization_token"] == "header.payload.signature"
    assert [request.method for request in requests] == [
        "HEAD",
        "DELETE",
        "HEAD",
    ]


def test_already_absent_object_is_idempotent_and_skips_delete(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404)

    _adapter(monkeypatch, handler).delete_if_present(PATH)

    assert [request.method for request in requests] == ["HEAD"]


def test_success_response_is_not_enough_if_object_still_exists(monkeypatch):
    head_count = 0

    def handler(request):
        nonlocal head_count
        if request.method == "HEAD":
            head_count += 1
            return httpx.Response(200)
        return httpx.Response(200, json=[])

    with pytest.raises(audio_store.StorageError):
        _adapter(monkeypatch, handler).delete_if_present(PATH)


def test_ambiguous_delete_timeout_is_accepted_only_after_absence(monkeypatch):
    head_count = 0

    def handler(request):
        nonlocal head_count
        if request.method == "HEAD":
            head_count += 1
            return httpx.Response(200 if head_count == 1 else 404)
        raise httpx.ReadTimeout("simulated timeout", request=request)

    _adapter(monkeypatch, handler).delete_if_present(PATH)


def test_ambiguous_delete_with_object_still_present_fails_closed(monkeypatch):
    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200)
        raise httpx.ReadTimeout("simulated timeout", request=request)

    with pytest.raises(audio_store.StorageError):
        _adapter(monkeypatch, handler).delete_if_present(PATH)


def test_adapter_rejects_paths_outside_its_namespace_before_network(monkeypatch):
    called = False

    def handler(request):
        nonlocal called
        called = True
        return httpx.Response(404)

    adapter = _adapter(monkeypatch, handler)
    with pytest.raises(audio_store.StorageError):
        adapter.delete_if_present(
            PATH.replace(str(NAMESPACE), "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        )
    assert called is False

def test_bad_request_is_not_mistaken_for_absence(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(400, json={"error": "invalid_request", "message": "bad path"})

    with pytest.raises(audio_store.StorageError):
        _adapter(monkeypatch, handler).delete_if_present(PATH)

    assert [request.method for request in requests] == ["HEAD"]

def test_supabase_structured_not_found_is_treated_as_absent(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            400,
            json={
                "statusCode": "404",
                "error": "not_found",
                "message": "Object not found",
            },
        )

    _adapter(monkeypatch, handler).delete_if_present(PATH)

    assert [request.method for request in requests] == ["HEAD"]


def test_cleanup_client_uses_project_key_and_restricted_jwt_separately(monkeypatch):
    binding = NamespaceBinding(
        namespace_id=NAMESPACE,
        environment="production",
        endpoint="https://project.supabase.co",
        bucket="songs",
    )
    monkeypatch.setattr(storage_lifecycle, "local_storage_selected", lambda: False)
    monkeypatch.setattr(
        audio_store,
        "_settings",
        lambda: (binding.endpoint, "configured-key", binding.bucket),
    )
    client = storage_lifecycle._client(
        binding,
        verification_only=True,
        api_key="sb_publishable_test",
        authorization_token="cleanup.header.payload",
    )
    try:
        assert client.headers["apikey"] == "sb_publishable_test"
        assert client.headers["authorization"] == "Bearer cleanup.header.payload"
    finally:
        import asyncio
        asyncio.run(client.aclose())


def test_cleanup_adapter_rejects_privileged_project_secret_key():
    binding = NamespaceBinding(
        namespace_id=NAMESPACE,
        environment="production",
        endpoint="https://project.supabase.co",
        bucket="songs",
    )
    with pytest.raises(audio_store.StorageError, match="secret keys"):
        storage_lifecycle.SupabaseStorageDeletionAdapter(
            binding,
            api_key="sb_secret_never_allowed",
            token_provider=FakeCleanupAuth(),
        )
