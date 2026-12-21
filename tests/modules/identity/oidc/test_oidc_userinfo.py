"""/userinfo: the claims of a live access token, only via the Authorization header."""

import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import NewAccessToken, OAuthClient, Status, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from identity_support import seed_client, seed_user
from web_support import Client

type Conn = AsyncConnection[TupleRow]

NO_ORIGIN: list[tuple[bytes, bytes]] = []


async def issue(
    conn: Conn,
    user: User,
    client: OAuthClient,
    scope: str = "openid profile",
    lifetime: timedelta = timedelta(minutes=10),
) -> str:
    token = secrets.token_urlsafe(32)
    await oidc_repo.insert_access_token(
        conn,
        NewAccessToken(token=token, client_id=client.id, user_id=user.id, scope=scope),
        hashlib.sha256(token.encode()).digest(),
        lifetime,
    )
    return token


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(db)


# --- the service --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_token_gives_the_claims_of_its_scope(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    token = await issue(db, alice, app, "openid profile")

    claims = await oidc_service.userinfo(db, token)

    assert claims == {
        "sub": str(alice.id),
        "name": alice.display_name,
        "preferred_username": "alice",
    }


@pytest.mark.asyncio
async def test_openid_alone_gives_only_the_subject(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    token = await issue(db, alice, app, "openid")

    assert await oidc_service.userinfo(db, token) == {"sub": str(alice.id)}


@pytest.mark.asyncio
async def test_email_is_never_claimed_verified(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    await db.execute(
        "UPDATE users SET email = 'alice@example.org' WHERE id = %s", [alice.id]
    )
    token = await issue(db, alice, app, "openid email")

    claims = await oidc_service.userinfo(db, token)

    assert claims is not None
    assert claims["email"] == "alice@example.org"
    assert claims["email_verified"] is False


@pytest.mark.asyncio
async def test_an_expired_token_gives_nothing(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    token = await issue(db, alice, app, lifetime=timedelta(seconds=-1))

    assert await oidc_service.userinfo(db, token) is None


@pytest.mark.asyncio
async def test_a_disabled_user_gives_nothing(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    token = await issue(db, alice, app)
    await accounts_repo.set_user_status(db, alice.id, Status.DISABLED)

    assert await oidc_service.userinfo(db, token) is None


@pytest.mark.asyncio
async def test_a_token_without_openid_gives_nothing(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    # Not issued today; /userinfo is OpenID Connect, so checked anyway.
    token = await issue(db, alice, app, "profile")

    assert await oidc_service.userinfo(db, token) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "x" * 5000, secrets.token_urlsafe(32)])
async def test_an_unknown_token_gives_nothing(
    db: Conn, alice: User, app: OAuthClient, token: str
) -> None:
    await issue(db, alice, app)

    assert await oidc_service.userinfo(db, token) is None


@pytest.mark.asyncio
async def test_the_hash_itself_is_not_a_token(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    token = await issue(db, alice, app)
    stored = hashlib.sha256(token.encode()).hexdigest()

    assert await oidc_service.userinfo(db, stored) is None


# --- over HTTP ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Issued:
    token: str
    user: User


@pytest_asyncio.fixture
async def issued(migrated_database: Secret) -> AsyncIterator[Issued]:
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, f"u{secrets.token_hex(6)}")
        client = await seed_client(conn)
        token = await issue(conn, user, client)
        await conn.commit()
    yield Issued(token=token, user=user)
    async with await AsyncConnection.connect(url) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.execute("DELETE FROM users WHERE id = %s", [user.id])
        await conn.commit()


def bearer(token: str) -> list[tuple[bytes, bytes]]:
    return [(b"authorization", f"Bearer {token}".encode())]


def assert_refused(response: Response, error: str | None) -> None:
    assert response.status == 401
    challenge = response.headers["www-authenticate"]
    if error is None:
        assert challenge == "Bearer"
    else:
        assert challenge == f'Bearer error="{error}"'
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_get_with_a_bearer_token_gives_the_claims(
    client: Client, issued: Issued
) -> None:
    response = await client._send("GET", "/userinfo", b"", bearer(issued.token))

    assert response.status == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/json")
    assert json.loads(response.body)["sub"] == str(issued.user.id)


@pytest.mark.asyncio
async def test_post_works_the_same(client: Client, issued: Issued) -> None:
    # OIDC Core 5.3.1: the UserInfo endpoint takes GET and POST.
    response = await client.post("/userinfo", {}, bearer(issued.token))

    assert response.status == 200
    assert json.loads(response.body)["sub"] == str(issued.user.id)


@pytest.mark.asyncio
async def test_without_a_token_the_client_is_told_to_bring_one(
    client: Client,
) -> None:
    assert_refused(await client.get("/userinfo"), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authorization",
    [
        b"Bearer " + secrets.token_urlsafe(32).encode(),
        b"Bearer",
        b"Bearer ",
        b"Bearer two words",
        b"Bearer " + b"x" * 5000,
        b"Basic dXNlcjpwYXNz",
        b'Bearer bad"quote',
    ],
)
async def test_a_bad_token_is_refused_as_invalid(
    client: Client, issued: Issued, authorization: bytes
) -> None:
    response = await client._send(
        "GET", "/userinfo", b"", [(b"authorization", authorization)]
    )

    assert_refused(response, "invalid_token")


@pytest.mark.asyncio
async def test_a_token_in_the_url_is_never_accepted(
    client: Client, issued: Issued
) -> None:
    # RFC 6750 2.3 allows it; URLs end up in logs and history, so we do not.
    response = await client.get(f"/userinfo?access_token={issued.token}")

    assert_refused(response, None)


@pytest.mark.asyncio
async def test_a_token_in_the_form_is_never_accepted(
    client: Client, issued: Issued
) -> None:
    response = await client.post("/userinfo", {"access_token": issued.token}, NO_ORIGIN)

    assert_refused(response, None)


@pytest.mark.asyncio
async def test_a_browser_page_on_another_site_cannot_post(
    client: Client, issued: Issued
) -> None:
    headers = [*bearer(issued.token), (b"origin", b"https://evil.example")]

    response = await client.post("/userinfo", {}, headers)

    assert response.status == 403
