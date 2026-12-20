import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from asgi_support import call
from cloud.core.csrf import (
    CSRF_COOKIE,
    OriginCheckMiddleware,
    csrf_token,
    csrf_valid,
    set_csrf_cookie,
)
from cloud.core.security_headers import SecurityHeadersMiddleware

HOST = [(b"host", b"cloud.example")]


async def ok(scope: Scope, receive: Receive, send: Send) -> None:
    await PlainTextResponse("ok")(scope, receive, send)


def request_with(headers: list[tuple[bytes, bytes]]) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


# --- OriginCheckMiddleware ------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.asyncio
async def test_safe_methods_are_not_checked(method: str) -> None:
    headers = [*HOST, (b"origin", b"https://evil.example")]

    response = await call(OriginCheckMiddleware(ok), method, "/", headers=headers)

    assert response.status == 200


@pytest.mark.parametrize("origin", [b"https://cloud.example", b"http://cloud.example"])
@pytest.mark.asyncio
async def test_same_origin_posts_pass(origin: bytes) -> None:
    headers = [*HOST, (b"origin", origin)]

    response = await call(OriginCheckMiddleware(ok), "POST", "/", headers=headers)

    assert response.status == 200


@pytest.mark.parametrize(
    "origin",
    [
        b"https://evil.example",
        b"https://cloud.example.evil.example",
        b"null",
        b"garbage",
    ],
)
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.asyncio
async def test_cross_origin_writes_are_refused(origin: bytes, method: str) -> None:
    headers = [*HOST, (b"origin", origin)]

    response = await call(OriginCheckMiddleware(ok), method, "/", headers=headers)

    assert (response.status, response.body) == (403, b"Forbidden")


@pytest.mark.asyncio
async def test_without_origin_a_cross_site_fetch_is_refused() -> None:
    headers = [*HOST, (b"sec-fetch-site", b"cross-site")]

    response = await call(OriginCheckMiddleware(ok), "POST", "/", headers=headers)

    assert response.status == 403


@pytest.mark.asyncio
async def test_without_origin_or_fetch_metadata_the_token_decides() -> None:
    # Old browsers and non-browser clients send neither header; the form
    # token check (csrf_valid) still applies to them.
    response = await call(OriginCheckMiddleware(ok), "POST", "/", headers=HOST)

    assert response.status == 200


# --- tokens -------------------------------------------------------------------


def test_csrf_token_reuses_a_well_formed_cookie() -> None:
    token = "A" * 43

    assert (
        csrf_token(request_with([(b"cookie", f"{CSRF_COOKIE}={token}".encode())]))
        == token
    )


@pytest.mark.parametrize(
    "cookie", [b"", b"__Host-csrf=short", b"__Host-csrf=" + b"x" * 300]
)
def test_csrf_token_replaces_a_missing_or_odd_cookie(cookie: bytes) -> None:
    headers = [(b"cookie", cookie)] if cookie else []

    token = csrf_token(request_with(headers))

    assert len(token) == 43
    assert token.encode() not in cookie


def test_matching_token_and_cookie_are_valid() -> None:
    token = "B" * 43
    request = request_with([(b"cookie", f"{CSRF_COOKIE}={token}".encode())])

    assert csrf_valid(request, token)


@pytest.mark.parametrize("submitted", [None, "", "C" * 43])
def test_missing_or_different_tokens_are_invalid(submitted: str | None) -> None:
    request = request_with([(b"cookie", f"{CSRF_COOKIE}={'B' * 43}".encode())])

    assert not csrf_valid(request, submitted)


def test_a_token_without_a_cookie_is_invalid() -> None:
    assert not csrf_valid(request_with([]), "B" * 43)


def test_the_cookie_is_host_only_secure_and_httponly() -> None:
    response = PlainTextResponse("x")

    set_csrf_cookie(response, "D" * 43)

    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{CSRF_COOKIE}={'D' * 43};")
    for attribute in ("HttpOnly", "Path=/", "SameSite=lax", "Secure"):
        assert attribute in cookie
    assert "Domain" not in cookie


# --- SecurityHeadersMiddleware --------------------------------------------


@pytest.mark.asyncio
async def test_every_response_gets_the_security_headers() -> None:
    response = await call(SecurityHeadersMiddleware(ok), "GET", "/")

    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["x-frame-options"] == "DENY"


@pytest.mark.asyncio
async def test_referrer_policy_lets_browsers_send_our_own_origin() -> None:
    # With "no-referrer" browsers send `Origin: null` on our own form posts
    # (Fetch spec), and OriginCheckMiddleware rightly refuses those: login
    # would always fail. "same-origin" still sends nothing to other sites.
    response = await call(SecurityHeadersMiddleware(ok), "GET", "/")

    assert response.headers["referrer-policy"] not in {"no-referrer", ""}
    assert response.headers["referrer-policy"] == "same-origin"
