"""Adding a passkey through the real app: /account/passkeys and the script."""

import json
import re

import pytest

from asgi_support import Response
from cloud.modules.identity.accounts import credentials
from web_support import PASSWORD, Client, csrf_from
from webauthn_support import SoftAuthenticator

ORIGIN = "http://localhost:8000"  # config_support's public origin


async def options(client: Client, password: str = PASSWORD) -> Response:
    page = await client.get("/account/mfa")
    return await client.post(
        "/account/passkeys/options",
        {"csrf_token": await csrf_from(page), "password": password},
    )


async def finish(client: Client, name: str, response: str) -> Response:
    page = await client.get("/account/mfa")
    return await client.post(
        "/account/passkeys",
        {"csrf_token": await csrf_from(page), "name": name, "response": response},
    )


async def add_passkey(client: Client, name: str = "Laptop") -> Response:
    answer = await options(client)
    assert answer.status == 200
    device = SoftAuthenticator(origin=ORIGIN)
    return await finish(client, name, device.register(answer.body.decode()))


@pytest.mark.asyncio
async def test_the_page_loads_the_script_without_inline_code(
    client: Client, username: str
) -> None:
    await client.login(username)

    page = await client.get("/account/mfa")

    assert b'<script src="/static/identity/passkeys.js" defer></script>' in page.body
    # The CSP forbids inline scripts; the page must not need any.
    assert page.body.count(b"<script") == 1
    assert b'id="passkey-form"' in page.body


@pytest.mark.asyncio
async def test_the_script_is_served_as_javascript(client: Client) -> None:
    response = await client.get("/static/identity/passkeys.js")

    assert response.status == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert b"navigator.credentials.create" in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/static/identity/../routes.py",
        "/static/identity/%2e%2e/routes.py",
        "/static/identity/missing.js",
        "/static/identity/",
    ],
)
async def test_nothing_else_is_served_from_static(client: Client, path: str) -> None:
    response = await client.get(path)

    assert response.status == 404
    assert b"import" not in response.body


@pytest.mark.asyncio
async def test_a_passkey_can_be_added(client: Client, username: str) -> None:
    await client.login(username)

    response = await add_passkey(client, name="Mijn <laptop>")

    assert response.status == 200
    assert json.loads(response.body) == {"ok": True}
    page = await client.get("/account/mfa")
    assert b"Mijn &lt;laptop&gt;" in page.body


@pytest.mark.asyncio
async def test_options_are_json_and_not_cached(client: Client, username: str) -> None:
    await client.login(username)

    response = await options(client)

    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.body)["rp"]["id"] == "localhost"


@pytest.mark.asyncio
async def test_options_with_a_wrong_password_are_refused(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await options(client, "not the right password")

    assert response.status == 400
    assert "error" in json.loads(response.body)


@pytest.mark.asyncio
async def test_a_bad_response_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    await options(client)

    response = await finish(client, "Laptop", "{}")

    assert response.status == 400
    assert "error" in json.loads(response.body)


@pytest.mark.asyncio
async def test_passkey_endpoints_need_a_csrf_token(
    client: Client, username: str
) -> None:
    await client.login(username)

    first = await client.post("/account/passkeys/options", {"password": PASSWORD})
    second = await client.post("/account/passkeys", {"name": "x", "response": "{}"})

    assert first.status == second.status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/account/passkeys/options", "/account/passkeys"])
async def test_passkey_endpoints_need_a_login(client: Client, path: str) -> None:
    token = await client.csrf()

    response = await client.post(path, {"csrf_token": token, "password": PASSWORD})

    # JSON, not a redirect: the script cannot follow a redirect to a page.
    assert response.status == 401
    assert "error" in json.loads(response.body)


@pytest.mark.asyncio
async def test_the_same_passkey_twice_gets_409(client: Client, username: str) -> None:
    await client.login(username)
    device = SoftAuthenticator(origin=ORIGIN)
    first = await options(client)
    await finish(client, "Laptop", device.register(first.body.decode()))

    again = await options(client)
    response = await finish(client, "Laptop", device.register(again.body.decode()))

    assert response.status == 409
    assert "error" in json.loads(response.body)


@pytest.mark.asyncio
async def test_guessing_the_password_for_options_gets_429(
    client: Client, username: str
) -> None:
    await client.login(username)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await options(client, "not the right password")

    response = await options(client)

    assert response.status == 429
    assert int(response.headers["retry-after"]) >= 1
    assert "error" in json.loads(response.body)


async def passkey_ids(client: Client) -> list[str]:
    page = await client.get("/account/mfa")
    return re.findall(r'name="passkey_id" value="([0-9a-f-]+)"', page.body.decode())


async def remove(client: Client, passkey_id: str, password: str = PASSWORD) -> Response:
    token = await csrf_from(await client.get("/account/mfa"))
    return await client.post(
        "/account/passkeys/remove",
        {"csrf_token": token, "passkey_id": passkey_id, "password": password},
    )


@pytest.mark.asyncio
async def test_a_passkey_can_be_removed(client: Client, username: str) -> None:
    await client.login(username)
    await add_passkey(client)
    [passkey_id] = await passkey_ids(client)

    response = await remove(client, passkey_id)

    assert response.status == 303
    assert response.headers["location"] == "/account/mfa"
    assert await passkey_ids(client) == []


@pytest.mark.asyncio
async def test_removing_with_a_wrong_password_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    await add_passkey(client)
    [passkey_id] = await passkey_ids(client)

    response = await remove(client, passkey_id, "not the right password")

    assert response.status == 400
    assert b'role="alert"' in response.body
    assert await passkey_ids(client) == [passkey_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("passkey_id", ["", "not-a-uuid", "1" * 500])
async def test_removing_with_a_bad_id_is_refused(
    client: Client, username: str, passkey_id: str
) -> None:
    await client.login(username)

    response = await remove(client, passkey_id)

    assert response.status == 400


@pytest.mark.asyncio
async def test_removing_needs_a_csrf_token(client: Client, username: str) -> None:
    await client.login(username)
    await add_passkey(client)
    [passkey_id] = await passkey_ids(client)

    response = await client.post(
        "/account/passkeys/remove", {"passkey_id": passkey_id, "password": PASSWORD}
    )

    assert response.status == 403
    assert await passkey_ids(client) == [passkey_id]
