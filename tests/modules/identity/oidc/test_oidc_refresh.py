"""Refresh tokens: offline_access only, rotated on every use, reuse ends the family."""

import asyncio
import hashlib
import ipaddress
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import NewRefreshToken, OAuthClient, Status, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply
from identity_support import seed_client, seed_user
from oidc_support import (
    REDIRECT,
    audit_count,
    body,
    error_of,
    exchange,
    fields,
    grant_for,
)

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.42")
OFFLINE = "openid profile offline_access"
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def session(db: Conn, alice: User) -> str:
    result = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="test"
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(
        db, redirect_uri=REDIRECT, first_party=True, scopes=ALL_SCOPES
    )


async def tokens_for(
    conn: Conn, user: User, session: str, client: OAuthClient, scope: str = OFFLINE
) -> dict[str, object]:
    grant = await grant_for(conn, user, session, client, scope)
    reply = await exchange(conn, fields(client, grant))
    assert reply.status == 200
    return body(reply)


@pytest_asyncio.fixture
async def first(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> dict[str, object]:
    return await tokens_for(db, alice, session, app)


def refresh_token_of(tokens: dict[str, object]) -> str:
    value = tokens["refresh_token"]
    assert isinstance(value, str)
    return value


async def refresh(
    conn: Conn, client: OAuthClient, token: str, **extra: str
) -> OAuthReply:
    form = [
        ("grant_type", "refresh_token"),
        ("refresh_token", token),
        ("client_id", client.client_id),
        *extra.items(),
    ]
    return await exchange(conn, [(k, v) for k, v in form if v != "-"])


async def count(conn: Conn, sql: str) -> int:
    cursor = await conn.execute(sql)
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


# --- who gets one -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_offline_access_gives_a_refresh_token(first: dict[str, object]) -> None:
    assert len(refresh_token_of(first)) >= 43
    assert first["scope"] == OFFLINE


@pytest.mark.asyncio
async def test_without_offline_access_there_is_none(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    tokens = await tokens_for(db, alice, session, app, "openid profile")

    assert "refresh_token" not in tokens


@pytest.mark.asyncio
async def test_a_client_not_registered_for_it_gets_none(
    db: Conn, alice: User, session: str
) -> None:
    plain = await seed_client(db, redirect_uri=REDIRECT, first_party=True)

    tokens = await tokens_for(db, alice, session, plain, OFFLINE)

    assert "refresh_token" not in tokens
    assert tokens["scope"] == "openid profile"


@pytest.mark.asyncio
async def test_only_hashes_are_stored(db: Conn, first: dict[str, object]) -> None:
    token = refresh_token_of(first)

    cursor = await db.execute(
        "SELECT count(*) FROM refresh_tokens WHERE token_hash = %s",
        [hashlib.sha256(token.encode()).digest()],
    )
    assert await cursor.fetchone() == (1,)
    cursor = await db.execute("SELECT * FROM refresh_tokens, refresh_token_families")
    assert token not in repr(await cursor.fetchall())


# --- rotation -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refresh_gives_new_tokens(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    reply = await refresh(db, app, refresh_token_of(first))

    assert reply.status == 200
    found = body(reply)
    assert found["token_type"] == "Bearer"
    assert found["expires_in"] == 600
    assert found["scope"] == OFFLINE
    assert found["access_token"] != first["access_token"]
    assert refresh_token_of(found) != refresh_token_of(first)
    assert await audit_count(db, "identity.oauth_token_refreshed") == 1


@pytest.mark.asyncio
async def test_the_new_access_token_works_at_userinfo(
    db: Conn, alice: User, app: OAuthClient, first: dict[str, object]
) -> None:
    found = body(await refresh(db, app, refresh_token_of(first)))

    claims = await oidc_service.userinfo(db, str(found["access_token"]))

    assert claims is not None and claims["sub"] == str(alice.id)


@pytest.mark.asyncio
async def test_the_chain_goes_on(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    token = refresh_token_of(first)
    for _ in range(3):
        reply = await refresh(db, app, token)
        assert reply.status == 200
        token = refresh_token_of(body(reply))


@pytest.mark.asyncio
async def test_a_narrower_scope_keeps_the_family_scope(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    narrow = await refresh(db, app, refresh_token_of(first), scope="openid")

    assert body(narrow)["scope"] == "openid"
    full = await refresh(db, app, refresh_token_of(body(narrow)))
    assert body(full)["scope"] == OFFLINE  # RFC 6749 6: the refresh token's scope


@pytest.mark.asyncio
async def test_a_wider_scope_is_refused_and_costs_nothing(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    token = refresh_token_of(first)

    wider = await refresh(db, app, token, scope="openid profile email")

    assert error_of(wider) == "invalid_scope"
    assert (await refresh(db, app, token)).status == 200  # not used up


# --- reuse ends the family ----------------------------------------------------------


@pytest.mark.asyncio
async def test_using_a_refresh_token_twice_ends_the_whole_family(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    old = refresh_token_of(first)
    rotated = body(await refresh(db, app, old))

    again = await refresh(db, app, old)

    assert error_of(again) == "invalid_grant"
    # Whoever has the newer token, thief or app, is cut off too (RFC 9700 4.14.2).
    assert error_of(await refresh(db, app, refresh_token_of(rotated))) == (
        "invalid_grant"
    )
    assert await oidc_service.userinfo(db, str(rotated["access_token"])) is None
    assert await oidc_service.userinfo(db, str(first["access_token"])) is None
    assert await audit_count(db, "identity.oauth_refresh_reused") == 1


@pytest.mark.asyncio
async def test_another_client_presenting_it_ends_the_family(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    other = await seed_client(
        db, redirect_uri=REDIRECT, first_party=True, scopes=ALL_SCOPES
    )
    token = refresh_token_of(first)

    assert error_of(await refresh(db, other, token)) == "invalid_grant"

    assert error_of(await refresh(db, app, token)) == "invalid_grant"
    assert await audit_count(db, "identity.oauth_refresh_reused") == 1


@pytest.mark.asyncio
async def test_other_families_of_the_user_are_untouched(
    db: Conn, alice: User, session: str, app: OAuthClient, first: dict[str, object]
) -> None:
    second = await tokens_for(db, alice, session, app)
    old = refresh_token_of(first)
    await refresh(db, app, old)

    await refresh(db, app, old)  # reuse: ends the first family only

    assert (await refresh(db, app, refresh_token_of(second))).status == 200


# --- expiry and the user --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_idle_refresh_token_expires(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    await db.execute("UPDATE refresh_tokens SET expires_at = now() - interval '1s'")

    assert error_of(await refresh(db, app, refresh_token_of(first))) == (
        "invalid_grant"
    )


@pytest.mark.asyncio
async def test_a_family_ends_after_its_lifetime(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    await db.execute(
        "UPDATE refresh_token_families SET expires_at = now() - interval '1s'"
    )

    assert error_of(await refresh(db, app, refresh_token_of(first))) == (
        "invalid_grant"
    )


@pytest.mark.asyncio
async def test_lifetimes_are_14_days_idle_and_30_days_in_all(
    db: Conn, first: dict[str, object]
) -> None:
    cursor = await db.execute(
        "SELECT t.expires_at - now(), f.expires_at - now()"
        " FROM refresh_tokens t JOIN refresh_token_families f ON f.id = t.family_id"
    )
    row = await cursor.fetchone()
    assert row is not None
    assert timedelta(days=14) - timedelta(minutes=1) < row[0] <= timedelta(days=14)
    assert timedelta(days=30) - timedelta(minutes=1) < row[1] <= timedelta(days=30)


@pytest.mark.asyncio
async def test_a_rotated_token_never_outlives_its_family(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    await db.execute(
        "UPDATE refresh_token_families SET expires_at = now() + interval '1 day'"
    )

    await refresh(db, app, refresh_token_of(first))

    longest = await count(
        db,
        "SELECT count(*) FROM refresh_tokens t"
        " JOIN refresh_token_families f ON f.id = t.family_id"
        " WHERE t.used_at IS NULL AND t.expires_at > f.expires_at",
    )
    assert longest == 0


@pytest.mark.asyncio
async def test_a_disabled_user_gets_no_new_tokens(
    db: Conn, alice: User, app: OAuthClient, first: dict[str, object]
) -> None:
    await accounts_repo.set_user_status(db, alice.id, Status.DISABLED)

    reply = await refresh(db, app, refresh_token_of(first))

    assert error_of(reply) == "invalid_grant"


@pytest.mark.asyncio
async def test_a_client_no_longer_allowed_offline_access_is_refused(
    db: Conn, app: OAuthClient, first: dict[str, object]
) -> None:
    await db.execute(
        "UPDATE oauth_clients SET scopes = '{openid,profile}' WHERE id = %s", [app.id]
    )

    reply = await refresh(db, app, refresh_token_of(first))

    assert error_of(reply) == "unauthorized_client"


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "x" * 5000, "unknown-refresh-token", "-"])
async def test_an_unknown_refresh_token_is_refused(
    db: Conn, app: OAuthClient, first: dict[str, object], token: str
) -> None:
    reply = await refresh(db, app, token)

    assert error_of(reply) in ("invalid_grant", "invalid_request")


@pytest.mark.asyncio
async def test_ended_families_are_purged(
    db: Conn, alice: User, session: str, app: OAuthClient, first: dict[str, object]
) -> None:
    await db.execute(
        "UPDATE refresh_token_families SET expires_at = now() - interval '1s'"
    )

    await tokens_for(db, alice, session, app)

    assert await count(db, "SELECT count(*) FROM refresh_token_families") == 1


# --- two uses at the same moment ------------------------------------------------------


@pytest.mark.asyncio
async def test_two_uses_at_once_give_one_success_and_end_the_family(
    migrated_database: Secret,
) -> None:
    # Two connections, as two app instances would: the row lock makes them
    # take turns, and the second one counts as a reuse.
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as setup:
        user = await seed_user(setup, f"u{secrets.token_hex(6)}")
        client = await seed_client(setup, scopes=ALL_SCOPES, first_party=True)
        family = uuid.uuid7()
        token = secrets.token_urlsafe(32)
        await oidc_repo.insert_refresh_family(
            setup,
            NewRefreshToken(
                token=token,
                family_id=family,
                new_family=True,
                client_id=client.id,
                user_id=user.id,
                scope=OFFLINE,
                auth_time=datetime.now(UTC),
            ),
            timedelta(days=30),
        )
        await oidc_repo.insert_refresh_token(
            setup, family, hashlib.sha256(token.encode()).digest(), timedelta(days=14)
        )
        await setup.commit()

    async def use() -> OAuthReply:
        async with await AsyncConnection.connect(url) as conn, conn.transaction():
            return await refresh(conn, client, token)

    try:
        replies = await asyncio.gather(use(), use())

        assert sorted(reply.status for reply in replies) == [200, 400]
        async with await AsyncConnection.connect(url) as check:
            cursor = await check.execute(
                "SELECT revoked_at IS NOT NULL FROM refresh_token_families"
                " WHERE id = %s",
                [family],
            )
            assert await cursor.fetchone() == (True,)
    finally:
        async with await AsyncConnection.connect(url) as cleanup:
            await cleanup.execute(
                "DELETE FROM oauth_clients WHERE id = %s", [client.id]
            )
            await cleanup.execute("DELETE FROM users WHERE id = %s", [user.id])
            await cleanup.commit()
