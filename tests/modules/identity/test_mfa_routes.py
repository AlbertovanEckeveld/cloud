"""Setting up TOTP through the real app: /account/mfa."""

import re

import pyotp
import pytest

from asgi_support import Response
from web_support import Client, csrf_from


def secret_on(page: Response) -> str:
    found = re.search(rb'<code id="totp-secret">([A-Z2-7 ]+)</code>', page.body)
    assert found is not None
    return found.group(1).decode().replace(" ", "")


async def start_setup(client: Client) -> Response:
    # The home page always has a form (logout), so always a CSRF token.
    token = await csrf_from(await client.get("/"))
    return await client.post("/account/mfa/setup", {"csrf_token": token})


async def confirm(client: Client, page: Response, code: str) -> Response:
    return await client.post(
        "/account/mfa/confirm", {"csrf_token": await csrf_from(page), "code": code}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_anonymous_users_are_sent_to_login(client: Client, method: str) -> None:
    if method == "GET":
        response = await client.get("/account/mfa")
    else:
        token = await client.csrf()
        response = await client.post("/account/mfa/setup", {"csrf_token": token})

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_status_page_offers_setup(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/account/mfa")

    assert page.status == 200
    assert b'action="/account/mfa/setup"' in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_setup_shows_qr_code_and_secret(client: Client, username: str) -> None:
    await client.login(username)

    page = await start_setup(client)

    assert page.status == 200
    assert b"<svg" in page.body
    assert len(secret_on(page)) == 32
    # The secret is on this page: it must not be kept in any cache.
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_setup_needs_a_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post("/account/mfa/setup", {})

    assert response.status == 403


@pytest.mark.asyncio
async def test_a_correct_code_turns_it_on(client: Client, username: str) -> None:
    await client.login(username)
    page = await start_setup(client)

    response = await confirm(client, page, pyotp.TOTP(secret_on(page)).now())

    assert response.status == 303
    assert response.headers["location"] == "/account/mfa"
    status = await client.get("/account/mfa")
    assert b"staat aan" in status.body
    assert b'action="/account/mfa/setup"' not in status.body


@pytest.mark.asyncio
async def test_a_wrong_code_shows_the_same_qr_code_again(
    client: Client, username: str
) -> None:
    # A typo must not force the user to scan a new code.
    await client.login(username)
    page = await start_setup(client)
    secret = secret_on(page)
    right = pyotp.TOTP(secret).now()
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"

    response = await confirm(client, page, wrong)

    assert response.status == 400
    assert b'role="alert"' in response.body
    assert secret_on(response) == secret
    assert (await confirm(client, response, right)).status == 303


@pytest.mark.asyncio
async def test_an_overlong_code_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    page = await start_setup(client)

    response = await confirm(client, page, "1" * 1000)

    assert response.status == 400


@pytest.mark.asyncio
async def test_setup_when_already_on_keeps_the_secret(
    client: Client, username: str
) -> None:
    await client.login(username)
    page = await start_setup(client)
    secret = secret_on(page)
    await confirm(client, page, pyotp.TOTP(secret).now())

    again = await start_setup(client)

    assert again.status == 303
    assert again.headers["location"] == "/account/mfa"
    assert secret.encode() not in again.body


@pytest.mark.asyncio
async def test_confirm_without_setup_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    page = await client.get("/account/mfa")

    response = await confirm(client, page, "123456")

    assert response.status == 400
