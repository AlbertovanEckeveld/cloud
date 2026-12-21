"""GET and POST /authorize over HTTP, and the way back after logging in."""

import base64
import hashlib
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
from web_support import Client, csrf_from

REDIRECT = "https://app.example/callback"


async def committed_client(url: Secret, *, first_party: bool) -> OAuthClient:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        client = await seed_client(conn, redirect_uri=REDIRECT, first_party=first_party)
        await conn.commit()
    return client


@pytest_asyncio.fixture
async def app(migrated_database: Secret) -> AsyncIterator[OAuthClient]:
    client = await committed_client(migrated_database, first_party=False)
    yield client
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.commit()


@pytest_asyncio.fixture
async def own_app(migrated_database: Secret) -> AsyncIterator[OAuthClient]:
    client = await committed_client(migrated_database, first_party=True)
    yield client
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.commit()


def authorize_path(client: OAuthClient, **overrides: str) -> str:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": REDIRECT,
        "scope": "openid profile",
        "state": "xyz",
        "nonce": secrets.token_urlsafe(16),
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        **overrides,
    }
    return "/authorize?" + urlencode(query)


def onward_url(page: Response) -> str:
    """The app URL on the "back to the app" page (meta refresh and link)."""
    found = re.search(rb'<a id="onward" href="([^"]+)"', page.body)
    assert found is not None
    return unescape(found.group(1).decode())


def code_in(url: str) -> dict[str, list[str]]:
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == REDIRECT
    return parse_qs(parts.query)


# --- not logged in ------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_users_log_in_first_and_come_back(
    client: Client, username: str, own_app: OAuthClient
) -> None:
    path = authorize_path(own_app)

    first = await client.get(path)

    assert first.status == 303
    assert first.headers["location"] == "/login"
    assert "__Host-return" in client.cookies
    login = await client.login(username)
    assert login.headers["location"] == "/"
    home = await client.get("/")
    assert home.status == 303
    assert home.headers["location"] == path
    assert "__Host-return" not in client.cookies  # used once
    done = await client.get(path)
    assert "code" in code_in(onward_url(done))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "planted",
    [
        "https://evil.example/",
        "//evil.example/authorize?x",
        "/authorize?x\\@evil.example",
        "/logout",
        "/authorize?" + "a" * 3000,
    ],
)
async def test_a_planted_return_cookie_goes_nowhere(
    client: Client, username: str, planted: str
) -> None:
    await client.login(username)
    client.cookies["__Host-return"] = base64.urlsafe_b64encode(
        planted.encode()
    ).decode()

    home = await client.get("/")

    assert home.status == 200  # the home page itself, no redirect


@pytest.mark.asyncio
async def test_a_garbage_return_cookie_is_ignored(
    client: Client, username: str
) -> None:
    await client.login(username)
    client.cookies["__Host-return"] = "%%%not-base64%%%"

    assert (await client.get("/")).status == 200


# --- consent -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_third_party_app_shows_the_consent_page(
    client: Client, username: str, app: OAuthClient
) -> None:
    await client.login(username)

    page = await client.get(authorize_path(app))

    assert page.status == 200
    assert b"Testapp" in page.body
    assert b"Je naam en gebruikersnaam" in page.body
    assert page.headers["cache-control"] == "no-store"
    # On the way to another app: no menu of ours around the decision.
    assert b'class="sidebar"' not in page.body
    assert b'class="plain"' in page.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "expected"), [("allow", "code"), ("deny", "error")]
)
async def test_the_consent_form_decides(
    client: Client, username: str, app: OAuthClient, decision: str, expected: str
) -> None:
    await client.login(username)
    path = authorize_path(app)
    page = await client.get(path)

    answer = await client.post(
        path, {"csrf_token": await csrf_from(page), "decision": decision}
    )

    assert answer.status == 200
    assert expected in code_in(onward_url(answer))


@pytest.mark.asyncio
async def test_the_consent_form_needs_a_csrf_token(
    client: Client, username: str, app: OAuthClient
) -> None:
    await client.login(username)
    path = authorize_path(app)
    await client.get(path)

    answer = await client.post(path, {"decision": "allow"})

    assert answer.status == 403


@pytest.mark.asyncio
async def test_an_unknown_decision_is_refused(
    client: Client, username: str, app: OAuthClient
) -> None:
    await client.login(username)
    path = authorize_path(app)
    page = await client.get(path)

    answer = await client.post(
        path, {"csrf_token": await csrf_from(page), "decision": "maybe"}
    )

    assert answer.status == 400


# --- the way back to the app ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_app_is_reached_by_a_page_not_a_redirect(
    client: Client, username: str, own_app: OAuthClient
) -> None:
    # form-action 'self' also applies to redirects after a form post (the
    # login form): a 302 to the app could be blocked by the browser.
    await client.login(username)

    page = await client.get(authorize_path(own_app))

    assert page.status == 200
    assert "location" not in page.headers
    url = onward_url(page)
    assert b'<meta http-equiv="refresh" content="0; url=' in page.body
    assert code_in(url)["state"] == ["xyz"]
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [{"redirect_uri": "https://evil.example/cb"}, {"client_id": "nobody-at-all-123"}],
)
async def test_a_bad_client_or_redirect_shows_an_error_here(
    client: Client, username: str, app: OAuthClient, override: dict[str, str]
) -> None:
    await client.login(username)

    page = await client.get(authorize_path(app, **override))

    assert page.status == 400
    assert b"evil.example" not in page.body
    assert b'id="onward"' not in page.body


# --- odd requests -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_overlong_query_is_refused_and_not_remembered(
    client: Client,
) -> None:
    response = await client.get("/authorize?state=" + "x" * 5000)

    assert response.status == 400
    assert "__Host-return" not in client.cookies


@pytest.mark.asyncio
async def test_an_anonymous_decision_is_sent_to_login(
    client: Client, app: OAuthClient
) -> None:
    token = await client.csrf()

    response = await client.post(
        authorize_path(app), {"csrf_token": token, "decision": "allow"}
    )

    assert response.status == 303
    assert response.headers["location"] == "/login"
