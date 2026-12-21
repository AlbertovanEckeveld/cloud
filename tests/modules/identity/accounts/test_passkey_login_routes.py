"""Logging in with a passkey through the real app: /login/passkey."""

import json

import pytest

from asgi_support import Response
from cloud.modules.identity.accounts import credentials
from web_support import PASSWORD, Client, csrf_from
from webauthn_support import SoftAuthenticator, from_b64url

ORIGIN = "http://localhost:8000"  # config_support's public origin
PASSKEY_COOKIE = "__Host-passkey"


async def passkey_for(client: Client, username: str) -> tuple[SoftAuthenticator, bytes]:
    """A passkey for `username` (then logged out), and its user handle."""
    await client.login(username)
    token = await csrf_from(await client.get("/account/mfa"))
    options = await client.post(
        "/account/passkeys/options", {"csrf_token": token, "password": PASSWORD}
    )
    device = SoftAuthenticator(origin=ORIGIN)
    added = await client.post(
        "/account/passkeys",
        {
            "csrf_token": token,
            "name": "Laptop",
            "response": device.register(options.body.decode()),
        },
    )
    assert added.status == 200
    await client.post("/logout", {"csrf_token": token})
    return device, from_b64url(json.loads(options.body)["user"]["id"])


async def passkey_options(client: Client) -> Response:
    token = await client.csrf()
    return await client.post("/login/passkey/options", {"csrf_token": token})


async def send(client: Client, answer: str) -> Response:
    token = await client.csrf()
    return await client.post(
        "/login/passkey", {"csrf_token": token, "response": answer}
    )


def cookie_header(response: Response, name: str) -> str:
    return next(c for c in response.set_cookies if c.startswith(f"{name}="))


@pytest.mark.asyncio
async def test_login_page_offers_a_passkey_button_without_inline_code(
    client: Client,
) -> None:
    page = await client.get("/login")

    assert b'id="passkey-login"' in page.body
    assert b'<script src="/static/identity/passkey-login.js" defer>' in page.body
    assert page.body.count(b"<script") == 1


@pytest.mark.asyncio
async def test_the_login_script_is_served(client: Client) -> None:
    response = await client.get("/static/identity/passkey-login.js")

    assert response.status == 200
    assert b"navigator.credentials.get" in response.body


@pytest.mark.asyncio
async def test_options_set_a_short_lived_browser_cookie(client: Client) -> None:
    response = await passkey_options(client)

    assert response.status == 200
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.body)["rpId"] == "localhost"
    cookie = cookie_header(response, PASSKEY_COOKIE).lower()
    for attribute in ("secure", "httponly", "samesite=lax", "path=/", "max-age=300"):
        assert attribute in cookie


@pytest.mark.asyncio
async def test_a_passkey_logs_in(client: Client, username: str) -> None:
    device, handle = await passkey_for(client, username)
    options = await passkey_options(client)

    response = await send(client, device.authenticate(options.body.decode(), handle))

    assert response.status == 200
    assert json.loads(response.body) == {"ok": True}
    assert "__Host-session" in client.cookies
    assert PASSKEY_COOKIE not in client.cookies
    assert (await client.get("/")).status == 200


@pytest.mark.asyncio
async def test_a_bad_answer_is_refused(client: Client, username: str) -> None:
    await passkey_options(client)

    response = await send(client, "{}")

    assert response.status == 400
    assert "error" in json.loads(response.body)
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_an_answer_without_options_starts_over(client: Client) -> None:
    response = await send(client, "{}")

    assert response.status == 400
    assert "error" in json.loads(response.body)


@pytest.mark.asyncio
async def test_passkey_login_needs_a_csrf_token(client: Client) -> None:
    await client.csrf()

    first = await client.post("/login/passkey/options", {})
    second = await client.post("/login/passkey", {"response": "{}"})

    assert first.status == second.status == 403


@pytest.mark.asyncio
async def test_a_cross_site_passkey_login_is_refused(client: Client) -> None:
    token = await client.csrf()

    response = await client.post(
        "/login/passkey",
        {"csrf_token": token, "response": "{}"},
        extra_headers=[(b"origin", b"https://evil.example")],
    )

    assert response.status == 403


@pytest.mark.asyncio
async def test_too_many_failures_get_429(client: Client) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_IP):
        await passkey_options(client)
        await send(client, "{}")

    await passkey_options(client)
    response = await send(client, "{}")

    assert response.status == 429
    assert int(response.headers["retry-after"]) >= 1
