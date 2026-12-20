"""POST /token over HTTP: the way an app exchanges its code."""

import base64
import hashlib
import json
import re
import secrets
from collections.abc import AsyncIterator
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.models import OAuthClient
from identity_support import seed_client
from web_support import Client

REDIRECT = "https://app.example/callback"
NO_ORIGIN: list[tuple[bytes, bytes]] = []  # an app, not a browser


@pytest_asyncio.fixture
async def own_app(migrated_database: Secret) -> AsyncIterator[OAuthClient]:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        client = await seed_client(conn, redirect_uri=REDIRECT, first_party=True)
        await conn.commit()
    yield client
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.commit()


async def code_and_verifier(client: Client, app: OAuthClient) -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "response_type": "code",
        "client_id": app.client_id,
        "redirect_uri": REDIRECT,
        "scope": "openid",
        "state": "xyz",
        "nonce": secrets.token_urlsafe(16),
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
    }
    page = await client.get("/authorize?" + urlencode(query))
    found = re.search(rb'<a id="onward" href="([^"]+)"', page.body)
    assert found is not None
    url = unescape(found.group(1).decode())
    return parse_qs(urlsplit(url).query)["code"][0], verifier


def token_fields(app: OAuthClient, code: str, verifier: str) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": app.client_id,
        "code_verifier": verifier,
    }


def json_of(response: Response) -> dict[str, object]:
    found = json.loads(response.body)
    assert isinstance(found, dict)
    return found


def assert_never_cached(response: Response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["content-type"].startswith("application/json")


@pytest.mark.asyncio
async def test_an_app_exchanges_its_code_for_tokens(
    client: Client, username: str, own_app: OAuthClient
) -> None:
    await client.login(username)
    code, verifier = await code_and_verifier(client, own_app)
    app = Client(client.app, client.state)  # the app has no browser cookies

    response = await app.post(
        "/token", token_fields(own_app, code, verifier), NO_ORIGIN
    )

    assert response.status == 200
    assert_never_cached(response)
    found = json_of(response)
    assert found["token_type"] == "Bearer"
    assert isinstance(found["id_token"], str)


@pytest.mark.asyncio
async def test_a_refused_exchange_is_json_and_never_cached(
    client: Client, own_app: OAuthClient
) -> None:
    fields = token_fields(own_app, secrets.token_urlsafe(36), secrets.token_urlsafe(48))

    response = await client.post("/token", fields, NO_ORIGIN)

    assert response.status == 400
    assert_never_cached(response)
    assert json_of(response)["error"] == "invalid_grant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type", [b"application/json", b"multipart/form-data; boundary=x", b""]
)
async def test_only_a_urlencoded_form_is_accepted(
    client: Client, own_app: OAuthClient, content_type: bytes
) -> None:
    body = json.dumps({"grant_type": "authorization_code"}).encode()
    headers = [(b"content-length", str(len(body)).encode())]
    if content_type:
        headers.append((b"content-type", content_type))

    response = await client._send("POST", "/token", body, headers)

    assert response.status == 400
    assert_never_cached(response)
    assert json_of(response)["error"] == "invalid_request"


@pytest.mark.asyncio
async def test_a_browser_page_on_another_site_cannot_call_token(
    client: Client, own_app: OAuthClient
) -> None:
    # No CORS on purpose: a cross-site POST is refused before /token runs.
    fields = token_fields(own_app, secrets.token_urlsafe(36), secrets.token_urlsafe(48))

    response = await client.post(
        "/token", fields, [(b"origin", b"https://evil.example")]
    )

    assert response.status == 403
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.asyncio
async def test_token_only_takes_post(client: Client) -> None:
    assert (await client.get("/token")).status == 405


@pytest.mark.asyncio
async def test_a_wrong_client_secret_gets_a_basic_challenge(
    client: Client, migrated_database: Secret
) -> None:
    # RFC 6749 5.2: a client that tried the Authorization header gets 401
    # with WWW-Authenticate. Starlette lowercases the header name on the way.
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        app = await seed_client(conn, redirect_uri=REDIRECT, secret="s" * 43)
        await conn.commit()
    pair = base64.b64encode(f"{app.client_id}:{'t' * 43}".encode())
    try:
        response = await client.post(
            "/token",
            {"grant_type": "authorization_code", "code": "x", "code_verifier": "y"},
            [(b"authorization", b"Basic " + pair)],
        )
    finally:
        async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
            await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [app.id])
            await conn.commit()

    assert response.status == 401
    assert json_of(response)["error"] == "invalid_client"
    assert response.headers["www-authenticate"].startswith("Basic ")
    assert response.headers["cache-control"] == "no-store"
