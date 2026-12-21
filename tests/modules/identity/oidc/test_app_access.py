"""Apps with access: which apps hold a user's account, and taking it back.

Only one's own: the user's id comes from the session, and is in every
query as well.
"""

import ipaddress
import uuid

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import OAuthClient, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from identity_support import seed_client, seed_user
from oidc_support import Tokens, audit_count, digest, offline_tokens

type Conn = AsyncConnection[TupleRow]

IP = ipaddress.ip_address("192.0.2.91")
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


@pytest_asyncio.fixture
async def proxmox(db: Conn) -> OAuthClient:
    return await seed_client(db, name="Proxmox", scopes=ALL_SCOPES)


async def works(conn: Conn, tokens: Tokens) -> tuple[bool, bool]:
    found = await oidc_repo.find_refresh_token(conn, digest(tokens.refresh))
    refresh = found is not None and found.live and not found.reused
    return refresh, await oidc_service.userinfo(conn, tokens.access) is not None


async def names(conn: Conn, user: User) -> list[str]:
    return [a.client_name for a in await oidc_service.list_app_access(conn, user.id)]


# --- the list ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_app_with_a_refresh_family_is_listed(
    db: Conn, alice: User, proxmox: OAuthClient
) -> None:
    await offline_tokens(db, alice, proxmox)
    await offline_tokens(db, alice, proxmox)  # a second device

    [access] = await oidc_service.list_app_access(db, alice.id)

    assert (access.client_id, access.client_name) == (proxmox.id, "Proxmox")
    assert access.devices == 2
    assert access.scope == frozenset({"openid", "profile", "offline_access"})
    assert access.last_used is not None and access.since <= access.last_used


@pytest.mark.asyncio
async def test_only_ones_own_apps_are_listed(
    db: Conn, alice: User, bob: User, proxmox: OAuthClient
) -> None:
    await offline_tokens(db, bob, proxmox)

    assert await names(db, alice) == []
    assert await names(db, bob) == ["Proxmox"]


@pytest.mark.asyncio
async def test_ended_access_is_not_listed(
    db: Conn, alice: User, proxmox: OAuthClient
) -> None:
    revoked = await seed_client(db, name="Revoked", scopes=ALL_SCOPES)
    expired = await seed_client(db, name="Expired", scopes=ALL_SCOPES)
    idle = await seed_client(db, name="Idle", scopes=ALL_SCOPES)
    for client in (revoked, expired, idle):
        await offline_tokens(db, alice, client)
    await db.execute(
        "UPDATE refresh_token_families SET revoked_at = now() WHERE client_id = %s",
        [revoked.id],
    )
    await db.execute(
        "UPDATE refresh_token_families SET expires_at = now() WHERE client_id = %s",
        [expired.id],
    )
    await db.execute(
        "UPDATE refresh_tokens SET expires_at = now() WHERE family_id IN"
        " (SELECT id FROM refresh_token_families WHERE client_id = %s)",
        [idle.id],
    )

    assert await names(db, alice) == []


# --- taking it back ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_withdrawing_ends_the_apps_tokens_and_is_audited(
    db: Conn, alice: User, proxmox: OAuthClient
) -> None:
    tokens = await offline_tokens(db, alice, proxmox)

    await oidc_service.withdraw_app_access(db, alice.id, proxmox.id, ip=IP)

    assert await works(db, tokens) == (False, False)
    assert await names(db, alice) == []
    cursor = await db.execute(
        "SELECT actor_id, target_id, ip, details FROM audit_events"
        " WHERE created_at = now() AND action = 'identity.oauth_access_withdrawn'"
    )
    assert await cursor.fetchall() == [
        (alice.id, proxmox.client_id, IP, {"devices": 1, "consent": False})
    ]


@pytest.mark.asyncio
async def test_withdrawing_touches_no_other_user_or_app(
    db: Conn, alice: User, bob: User, proxmox: OAuthClient
) -> None:
    other = await seed_client(db, scopes=ALL_SCOPES)
    own_other = await offline_tokens(db, alice, other)
    bobs = await offline_tokens(db, bob, proxmox)
    await offline_tokens(db, alice, proxmox)

    await oidc_service.withdraw_app_access(db, alice.id, proxmox.id, ip=IP)

    assert await works(db, own_other) == (True, True)
    assert await works(db, bobs) == (True, True)


@pytest.mark.asyncio
async def test_nothing_to_withdraw_is_no_error_and_no_event(
    db: Conn, alice: User, bob: User, proxmox: OAuthClient
) -> None:
    # Someone else's app, or an id that does not exist: the same quiet answer.
    await offline_tokens(db, bob, proxmox)

    await oidc_service.withdraw_app_access(db, alice.id, proxmox.id, ip=IP)
    await oidc_service.withdraw_app_access(db, alice.id, uuid.uuid7(), ip=IP)

    assert await audit_count(db, "identity.oauth_access_withdrawn") == 0
    assert await names(db, bob) == ["Proxmox"]
