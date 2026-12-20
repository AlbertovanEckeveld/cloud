"""Ending app access: /revoke (RFC 7009) and the account actions that log out."""

import hashlib
import ipaddress
import json
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity import oidc_service, passwords, repo, service
from cloud.modules.identity.models import (
    NewAccessToken,
    NewRefreshToken,
    OAuthClient,
    Status,
    User,
)
from cloud.modules.identity.oauth_server import OAuthReply, OAuthRequest
from identity_support import seed_client, seed_user
from oidc_support import ISSUER, audit_count, body, error_of
from web_support import Client

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "an entirely different passphrase"
IP = ipaddress.ip_address("192.0.2.43")
OFFLINE = "openid profile offline_access"
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})
NO_ORIGIN: list[tuple[bytes, bytes]] = []


@dataclass(frozen=True, slots=True)
class Tokens:
    refresh: str
    access: str


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def offline_tokens(conn: Conn, user: User, client: OAuthClient) -> Tokens:
    """A refresh family with one refresh and one access token, as /token makes."""
    family = uuid.uuid7()
    refresh = secrets.token_urlsafe(32)
    access = secrets.token_urlsafe(32)
    await repo.insert_refresh_family(
        conn,
        NewRefreshToken(
            token=refresh,
            family_id=family,
            new_family=True,
            client_id=client.id,
            user_id=user.id,
            scope=OFFLINE,
            auth_time=datetime.now(UTC),
        ),
        timedelta(days=30),
    )
    await repo.insert_refresh_token(conn, family, digest(refresh), timedelta(days=14))
    await repo.insert_access_token(
        conn,
        NewAccessToken(
            token=access,
            client_id=client.id,
            user_id=user.id,
            scope=OFFLINE,
            family_id=family,
        ),
        digest(access),
        timedelta(minutes=10),
    )
    return Tokens(refresh=refresh, access=access)


async def revoke(
    conn: Conn, client: OAuthClient, value: str, **extra: str
) -> OAuthReply:
    form = [("token", value), ("client_id", client.client_id), *extra.items()]
    request = OAuthRequest(
        method="POST",
        uri=f"{ISSUER}/revoke",
        headers={"content-type": "application/x-www-form-urlencoded"},
        query=[],
        form=[(k, v) for k, v in form if v != "-"],
        from_query=False,
    )
    return await oidc_service.revoke(conn, request)


async def refresh_works(conn: Conn, token: str) -> bool:
    found = await repo.find_refresh_token(conn, digest(token))
    return found is not None and found.live and not found.reused


async def access_works(conn: Conn, token: str) -> bool:
    return await oidc_service.userinfo(conn, token) is not None


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    user = await seed_user(db, "alice")
    await repo.set_password_hash(db, user.id, await passwords.hash_password(PASSWORD))
    return user


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(db, scopes=ALL_SCOPES, first_party=True)


@pytest_asyncio.fixture
async def tokens(db: Conn, alice: User, app: OAuthClient) -> Tokens:
    return await offline_tokens(db, alice, app)


# --- /revoke --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoking_a_refresh_token_ends_its_family(
    db: Conn, app: OAuthClient, tokens: Tokens
) -> None:
    reply = await revoke(db, app, tokens.refresh, token_type_hint="refresh_token")

    assert reply.status == 200
    assert body(reply) == {}
    assert not await refresh_works(db, tokens.refresh)
    assert not await access_works(db, tokens.access)  # from the same family
    assert await audit_count(db, "identity.oauth_token_revoked") == 1


@pytest.mark.asyncio
async def test_revoking_an_access_token_ends_only_that_token(
    db: Conn, app: OAuthClient, tokens: Tokens
) -> None:
    reply = await revoke(db, app, tokens.access, token_type_hint="access_token")

    assert reply.status == 200
    assert not await access_works(db, tokens.access)
    assert await refresh_works(db, tokens.refresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", ["access_token", "refresh_token", "-"])
async def test_the_hint_is_only_a_hint(
    db: Conn, app: OAuthClient, tokens: Tokens, hint: str
) -> None:
    # RFC 7009 2.1: a wrong hint must not stop the revocation.
    assert (await revoke(db, app, tokens.refresh, token_type_hint=hint)).status == 200

    assert not await refresh_works(db, tokens.refresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [secrets.token_urlsafe(32), "x" * 5000, ""])
async def test_an_unknown_token_is_answered_alike_and_changes_nothing(
    db: Conn, app: OAuthClient, tokens: Tokens, token: str
) -> None:
    # RFC 7009 2.2: the answer says nothing about whether the token existed.
    reply = await revoke(db, app, token)

    assert reply.status == 200
    assert body(reply) == {}
    assert await refresh_works(db, tokens.refresh)
    assert await access_works(db, tokens.access)
    assert await audit_count(db, "identity.oauth_token_revoked") == 0


@pytest.mark.asyncio
async def test_a_client_cannot_revoke_the_tokens_of_another(
    db: Conn, tokens: Tokens
) -> None:
    other = await seed_client(db, scopes=ALL_SCOPES, first_party=True)

    assert error_of(await revoke(db, other, tokens.refresh)) == "invalid_grant"
    assert error_of(await revoke(db, other, tokens.access)) == "invalid_grant"

    assert await refresh_works(db, tokens.refresh)
    assert await access_works(db, tokens.access)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"client_id": secrets.token_urlsafe(16)}, "invalid_client"),
        ({"client_id": "-"}, "invalid_client"),
        ({"client_secret": "guess"}, "invalid_client"),
        ({"token": "-"}, "invalid_request"),
        ({"token_type_hint": "id_token"}, "unsupported_token_type"),
    ],
)
async def test_a_bad_request_revokes_nothing(
    db: Conn, app: OAuthClient, tokens: Tokens, change: dict[str, str], error: str
) -> None:
    fields = {"token": tokens.refresh, "client_id": app.client_id, **change}
    request = OAuthRequest(
        method="POST",
        uri=f"{ISSUER}/revoke",
        headers={},
        query=[],
        form=[(k, v) for k, v in fields.items() if v != "-"],
        from_query=False,
    )

    reply = await oidc_service.revoke(db, request)

    assert error_of(reply) == error
    assert await refresh_works(db, tokens.refresh)


@pytest.mark.asyncio
async def test_a_repeated_parameter_revokes_nothing(
    db: Conn, app: OAuthClient, tokens: Tokens
) -> None:
    reply = await revoke(db, app, tokens.refresh, token=tokens.access)

    assert error_of(reply) == "invalid_request"
    assert await refresh_works(db, tokens.refresh)
    assert await access_works(db, tokens.access)


# --- account actions end app access too ---------------------------------------


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    user = await seed_user(db, "root", platform_admin=True)
    await repo.set_password_hash(db, user.id, await passwords.hash_password(PASSWORD))
    return user


async def all_app_access_ended(conn: Conn, user: User, tokens: Tokens) -> bool:
    cursor = await conn.execute(
        "SELECT count(*) FROM refresh_token_families"
        " WHERE user_id = %s AND revoked_at IS NULL",
        [user.id],
    )
    live_families = await cursor.fetchone()
    cursor = await conn.execute(
        "SELECT count(*) FROM access_tokens WHERE user_id = %s", [user.id]
    )
    access = await cursor.fetchone()
    return (
        live_families == (0,)
        and access == (0,)
        and not await refresh_works(conn, tokens.refresh)
    )


@pytest.mark.asyncio
async def test_disabling_a_user_ends_their_app_access(
    db: Conn, admin: User, alice: User, tokens: Tokens
) -> None:
    # Otherwise enabling the account again would bring the old tokens back.
    assert await service.set_user_status(
        db, admin.id, alice.id, Status.DISABLED, PASSWORD, ip=IP
    )

    assert await all_app_access_ended(db, alice, tokens)


@pytest.mark.asyncio
async def test_enabling_a_user_ends_nothing(
    db: Conn, admin: User, alice: User, tokens: Tokens
) -> None:
    assert await service.set_user_status(
        db, admin.id, alice.id, Status.ACTIVE, PASSWORD, ip=IP
    )

    assert await refresh_works(db, tokens.refresh)


@pytest.mark.asyncio
async def test_a_password_reset_by_an_admin_ends_app_access(
    db: Conn, admin: User, alice: User, tokens: Tokens
) -> None:
    assert await service.admin_set_password(
        db, admin.id, alice.id, NEW_PASSWORD, PASSWORD, ip=IP
    )

    assert await all_app_access_ended(db, alice, tokens)


@pytest.mark.asyncio
async def test_changing_your_own_password_ends_app_access(
    db: Conn, alice: User, tokens: Tokens
) -> None:
    await service.change_password(db, alice.id, current=PASSWORD, new=NEW_PASSWORD)

    assert await all_app_access_ended(db, alice, tokens)


@pytest.mark.asyncio
async def test_resetting_mfa_ends_app_access(
    db: Conn, admin: User, alice: User, tokens: Tokens
) -> None:
    await service.reset_mfa(db, admin.id, alice.id)

    assert await all_app_access_ended(db, alice, tokens)


@pytest.mark.asyncio
async def test_other_users_keep_their_app_access(
    db: Conn, admin: User, alice: User, app: OAuthClient, tokens: Tokens
) -> None:
    bob = await seed_user(db, "bob")
    bobs = await offline_tokens(db, bob, app)

    await service.reset_mfa(db, admin.id, alice.id)

    assert await refresh_works(db, bobs.refresh)
    assert await access_works(db, bobs.access)


# --- over HTTP ------------------------------------------------------------------


@pytest_asyncio.fixture
async def committed(
    migrated_database: Secret,
) -> AsyncIterator[tuple[OAuthClient, Tokens]]:
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, f"u{secrets.token_hex(6)}")
        client = await seed_client(conn, scopes=ALL_SCOPES, first_party=True)
        tokens = await offline_tokens(conn, user, client)
        await conn.commit()
    yield client, tokens
    async with await AsyncConnection.connect(url) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.execute("DELETE FROM users WHERE id = %s", [user.id])
        await conn.commit()


@pytest.mark.asyncio
async def test_post_revoke_answers_200_and_is_never_cached(
    client: Client, committed: tuple[OAuthClient, Tokens]
) -> None:
    app, tokens = committed
    fields = {"token": tokens.refresh, "client_id": app.client_id}

    response = await client.post("/revoke", fields, NO_ORIGIN)

    assert response.status == 200
    assert json.loads(response.body) == {}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_revoke_only_takes_a_urlencoded_form(
    client: Client, committed: tuple[OAuthClient, Tokens]
) -> None:
    body_ = json.dumps({"token": committed[1].refresh}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body_)).encode()),
    ]

    response = await client._send("POST", "/revoke", body_, headers)

    assert response.status == 400
    assert json.loads(response.body)["error"] == "invalid_request"


@pytest.mark.asyncio
async def test_revoke_only_takes_post(client: Client) -> None:
    assert (await client.get("/revoke")).status == 405
