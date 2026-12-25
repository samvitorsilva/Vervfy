"""Regression tests for pre-parser upload gating and CSRF origin checks."""

import asyncio

from starlette.requests import Request

import auth
from request_limits import RequestSizeLimitMiddleware


def _request(headers):
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/api/account/email",
            "raw_path": b"/api/account/email",
            "query_string": b"",
            "root_path": "",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "client": ("192.0.2.1", 12345),
            "server": ("vervfy.com", 443),
        }
    )
    request.scope["session"] = {"csrf_token": "synthetic-valid-csrf"}
    return request


def test_csrf_accepts_configured_frontend_origin(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com/")
    monkeypatch.delenv("VERVFY_CSRF_ALLOWED_ORIGINS", raising=False)
    request = _request(
        {"Origin": "https://vervfy.com", "X-CSRF-Token": "synthetic-valid-csrf"}
    )
    auth.verify_api_csrf(request)


def test_csrf_rejects_untrusted_origin_even_with_valid_token(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com")
    request = _request(
        {"Origin": "https://attacker.invalid", "X-CSRF-Token": "synthetic-valid-csrf"}
    )
    try:
        auth.verify_api_csrf(request)
    except auth.HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("cross-origin request unexpectedly passed CSRF")


def test_csrf_rejects_null_origin(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com")
    request = _request(
        {"Origin": "null", "X-CSRF-Token": "synthetic-valid-csrf"}
    )
    try:
        auth.verify_api_csrf(request)
    except auth.HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("null origin unexpectedly passed CSRF")


def test_csrf_checks_referer_when_origin_is_absent(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com")
    request = _request(
        {"Referer": "https://attacker.invalid/page", "X-CSRF-Token": "synthetic-valid-csrf"}
    )
    try:
        auth.verify_api_csrf(request)
    except auth.HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("untrusted Referer unexpectedly passed CSRF")


def test_csrf_allows_non_browser_request_without_origin_when_token_is_valid(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com")
    request = _request({"X-CSRF-Token": "synthetic-valid-csrf"})
    auth.verify_api_csrf(request)


def test_upload_body_concurrency_is_limited_before_parser_runs():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def downstream(scope, receive, send):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestSizeLimitMiddleware(
            downstream,
            audio_bytes=1024,
            image_bytes=1024,
            overhead=128,
            upload_concurrency=1,
        )

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def invoke():
            messages = []

            async def send(message):
                messages.append(message)

            await middleware(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/api/library/upload",
                    "headers": [],
                },
                receive,
                send,
            )
            return messages

        first = asyncio.create_task(invoke())
        await entered.wait()
        second_messages = await invoke()
        assert second_messages[0]["status"] == 429
        assert calls == 1
        release.set()
        first_messages = await first
        assert first_messages[0]["status"] == 200
        assert calls == 1

    asyncio.run(scenario())


def test_b2_artwork_upload_has_its_own_pre_parser_size_limit():
    middleware = RequestSizeLimitMiddleware(
        lambda *_args: None,
        audio_bytes=50 * 1024 * 1024,
        image_bytes=5 * 1024 * 1024,
        overhead=1024 * 1024,
    )
    assert middleware.limit_for(
        "/api/b2/objects/tracks/synthetic-track/artwork"
    ) == 12 * 1024 * 1024 + 1024 * 1024
    assert middleware.limit_for(
        "/api/b2/objects/tracks/synthetic-track/audio"
    ) == 50 * 1024 * 1024 + 1024 * 1024


def test_csrf_accepts_configured_referer_with_path_and_query(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://vervfy.com")
    request = _request(
        {
            "Referer": "https://vervfy.com/library?search=ambient",
            "X-CSRF-Token": "synthetic-valid-csrf",
        }
    )
    auth.verify_api_csrf(request)
