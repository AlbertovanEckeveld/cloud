"""Confidential clients: a server-side app proves itself with a secret too.

PKCE stays required; the secret is only ever stored as its hash, shown
once, and a new one ends the old one at once.
"""

import hashlib
import ipaddress
import re

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import ClientType, OAuthClient, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply, OAuthRequest
from identity_support import seed_client, seed_user
from oidc_support import (
    ISSUER,
    OFFLINE,
    audit_count,
    basic,
    body,
    error_of,
    exchange,
    fields,
    grant_for,
)

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.81")
SECRET = "s" * 43
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})
GOOD = "https://app.example/callback"


async def with_password(conn: Conn, name: str, *, admin: bool = False) -> User:
    user = await seed_user(conn, name, platform_admin=admin)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    return await with_password(db, "alice")


@pytest_asyncio.fixture
async def root(db: Conn) -> User:
    return await with_password(db, "root", admin=True)


@pytest_asyncio.fixture
async def session(db: Conn, alice: User) -> str:
    result = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="test"
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


@pytest_asyncio.fixture
async def server_app(db: Conn) -> OAuthClient:
    return await seed_client(db, first_party=True, scopes=ALL_SCOPES, secret=SECRET)


async def code_exchange(
    conn: Conn,
    user: User,
    session: str,
    client: OAuthClient,
    headers: dict[str, str] | None,
    scope: str = "openid",
    **overrides: str,
) -> OAuthReply:
    grant = await grant_for(conn, user, session, client, scope)
    return await exchange(conn, fields(client, grant, **overrides), headers)


async def revoke(
    conn: Conn, client: OAuthClient, value: str, headers: dict[str, str]
) -> OAuthReply:
    request = OAuthRequest(
        method="POST",
        uri=f"{ISSUER}/revoke",
        headers={"content-type": "application/x-www-form-urlencoded", **headers},
        query=[],
        form=[("token", value)],
        from_query=False,
    )
    return await oidc_service.revoke(conn, request)


# --- /token -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_secret_in_the_basic_header_gets_tokens(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    # The client_id only in the header, as most server-side apps send it.
    reply = await code_exchange(
        db, alice, session, server_app, basic(server_app, SECRET), client_id="-"
    )

    assert reply.status == 200
    assert "id_token" in body(reply)


@pytest.mark.asyncio
async def test_the_header_name_may_be_written_any_way(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    headers = {"AUTHORIZATION": basic(server_app, SECRET)["authorization"]}

    reply = await code_exchange(db, alice, session, server_app, headers)

    assert reply.status == 200


@pytest.mark.asyncio
async def test_without_the_secret_there_are_no_tokens(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    # PKCE alone is not enough for a client registered with a secret.
    reply = await code_exchange(db, alice, session, server_app, None)

    assert reply.status == 401
    assert error_of(reply) == "invalid_client"


@pytest.mark.asyncio
async def test_a_wrong_secret_is_refused_with_a_challenge(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    reply = await code_exchange(
        db, alice, session, server_app, basic(server_app, "t" * 43)
    )

    assert reply.status == 401
    assert error_of(reply) == "invalid_client"
    assert reply.challenge is not None and reply.challenge.startswith("Basic")


@pytest.mark.asyncio
async def test_the_secret_in_the_form_is_not_accepted(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    # client_secret_post is not offered: a secret in a body ends up in logs.
    reply = await code_exchange(
        db, alice, session, server_app, None, client_secret=SECRET
    )

    assert reply.status == 401
    assert error_of(reply) == "invalid_client"


@pytest.mark.asyncio
async def test_pkce_is_still_required_with_the_secret(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    reply = await code_exchange(
        db, alice, session, server_app, basic(server_app, SECRET), code_verifier="-"
    )

    assert error_of(reply) == "invalid_request"  # code_verifier is missing


@pytest.mark.asyncio
async def test_a_header_for_another_client_than_the_form_is_refused(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    other = await seed_client(db, secret=SECRET)

    reply = await code_exchange(db, alice, session, server_app, basic(other, SECRET))

    assert reply.status == 401
    assert error_of(reply) == "invalid_client"


@pytest.mark.asyncio
async def test_a_public_client_cannot_use_a_secret(
    db: Conn, alice: User, session: str
) -> None:
    app = await seed_client(db, first_party=True)

    reply = await code_exchange(db, alice, session, app, basic(app, SECRET))

    assert reply.status == 401
    assert error_of(reply) == "invalid_client"


@pytest.mark.asyncio
async def test_a_refresh_needs_the_secret_too(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    headers = basic(server_app, SECRET)
    first = await code_exchange(db, alice, session, server_app, headers, OFFLINE)
    refresh = [
        ("grant_type", "refresh_token"),
        ("refresh_token", str(body(first)["refresh_token"])),
    ]

    refused = await exchange(db, refresh)
    assert error_of(refused) == "invalid_client"

    assert (await exchange(db, refresh, headers)).status == 200


# --- /revoke ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoking_needs_the_secret(
    db: Conn, alice: User, session: str, server_app: OAuthClient
) -> None:
    tokens = body(
        await code_exchange(db, alice, session, server_app, basic(server_app, SECRET))
    )
    access = str(tokens["access_token"])

    refused = await revoke(db, server_app, access, basic(server_app, "t" * 43))
    assert refused.status == 401
    assert await oidc_service.userinfo(db, access) is not None

    done = await revoke(db, server_app, access, basic(server_app, SECRET))
    assert done.status == 200
    assert await oidc_service.userinfo(db, access) is None


# --- the admin issues and rotates it ------------------------------------------------


async def create(conn: Conn, actor: User) -> oidc_service.ClientCreated | None:
    return await oidc_service.admin_create_client(
        conn,
        actor.id,
        name="Proxmox",
        redirect_uris=[GOOD],
        scopes=["openid", "profile"],
        first_party=False,
        organization_id=None,
        minimum_role=None,
        required_group_id=None,
        confidential=True,
        admin_password=PASSWORD,
        ip=IP,
    )


async def stored_hash(conn: Conn, client: OAuthClient) -> str | None:
    return await oidc_repo.get_oauth_client_secret_hash(conn, client.id)


@pytest.mark.asyncio
async def test_the_admin_gets_the_secret_once_and_only_its_hash_is_kept(
    db: Conn, root: User
) -> None:
    created = await create(db, root)

    assert created is not None and created.secret is not None
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", created.secret)
    assert created.client.client_type is ClientType.CONFIDENTIAL
    digest = hashlib.sha256(created.secret.encode()).hexdigest()
    assert await stored_hash(db, created.client) == digest
    assert created.secret not in repr(created)  # never in a log or traceback
    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE details::text LIKE %s",
        [f"%{created.secret}%"],
    )
    assert await cursor.fetchone() == (0,)


@pytest.mark.asyncio
async def test_a_public_client_gets_no_secret(db: Conn, root: User) -> None:
    created = await oidc_service.admin_create_client(
        db,
        root.id,
        name="Notes desktop",
        redirect_uris=[GOOD],
        scopes=["openid"],
        first_party=False,
        organization_id=None,
        minimum_role=None,
        required_group_id=None,
        confidential=False,
        admin_password=PASSWORD,
        ip=IP,
    )

    assert created is not None and created.secret is None
    assert await stored_hash(db, created.client) is None


@pytest.mark.asyncio
async def test_a_new_secret_ends_the_old_one_at_once(
    db: Conn, root: User, alice: User, session: str, server_app: OAuthClient
) -> None:
    new = await oidc_service.admin_rotate_secret(
        db, root.id, server_app.id, admin_password=PASSWORD, ip=IP
    )

    assert new is not None and new != SECRET
    old = await code_exchange(db, alice, session, server_app, basic(server_app, SECRET))
    assert error_of(old) == "invalid_client"
    fresh = await code_exchange(db, alice, session, server_app, basic(server_app, new))
    assert fresh.status == 200
    assert await audit_count(db, "identity.oauth_client_secret_rotated") == 1


@pytest.mark.asyncio
async def test_rotating_with_a_wrong_password_keeps_the_secret(
    db: Conn, root: User, server_app: OAuthClient
) -> None:
    before = await stored_hash(db, server_app)

    assert (
        await oidc_service.admin_rotate_secret(
            db, root.id, server_app.id, admin_password="wrong password!", ip=IP
        )
        is None
    )

    assert await stored_hash(db, server_app) == before


@pytest.mark.asyncio
async def test_a_member_cannot_rotate_a_secret(
    db: Conn, alice: User, server_app: OAuthClient
) -> None:
    before = await stored_hash(db, server_app)

    with pytest.raises(errors.NotAllowedError):
        await oidc_service.admin_rotate_secret(
            db, alice.id, server_app.id, admin_password=PASSWORD, ip=IP
        )

    assert await stored_hash(db, server_app) == before


@pytest.mark.asyncio
async def test_a_public_client_cannot_get_a_secret_later(db: Conn, root: User) -> None:
    # Its users already trust it as public; switching means a new client.
    app = await seed_client(db)

    with pytest.raises(errors.InvalidInputError):
        await oidc_service.admin_rotate_secret(
            db, root.id, app.id, admin_password=PASSWORD, ip=IP
        )
