"""Platform admins managing OAuth clients: list, view, create, change, delete.

A client decides where codes and tokens go, so every change asks for the
admin's password again (a stolen session alone must not add a redirect).
"""

import ipaddress
import uuid

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import ClientType, OAuthClient, Status, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from identity_support import seed_client, seed_user
from oidc_support import Tokens, audit_count, digest, offline_tokens

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.61")
GOOD = "https://app.example/callback"
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})
OPEN = {
    "organization": None,
    "minimum_role": None,
    "required_group": None,
}  # the access rule, audited


async def with_password(conn: Conn, name: str, *, admin: bool = False) -> User:
    user = await seed_user(conn, name, platform_admin=admin)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    return await with_password(db, "root", admin=True)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await with_password(db, "alice")


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(db, scopes=ALL_SCOPES, name="Proxmox")


async def create(
    conn: Conn,
    actor: User,
    *,
    password: str = PASSWORD,
    redirect_uris: list[str] | None = None,
    first_party: bool = False,
) -> OAuthClient | None:
    created = await oidc_service.admin_create_client(
        conn,
        actor.id,
        name="Notes desktop",
        redirect_uris=[GOOD] if redirect_uris is None else redirect_uris,
        scopes=["openid", "profile"],
        first_party=first_party,
        organization_id=None,
        minimum_role=None,
        required_group_id=None,
        confidential=False,
        admin_password=password,
        ip=IP,
    )
    return None if created is None else created.client


async def update(
    conn: Conn,
    actor: User,
    client: OAuthClient,
    *,
    password: str = PASSWORD,
    name: str = "Proxmox VE",
    redirect_uris: list[str] | None = None,
    scopes: list[str] | None = None,
    first_party: bool = False,
) -> bool:
    return await oidc_service.admin_update_client(
        conn,
        actor.id,
        client.id,
        name=name,
        redirect_uris=[GOOD] if redirect_uris is None else redirect_uris,
        scopes=sorted(ALL_SCOPES) if scopes is None else scopes,
        first_party=first_party,
        organization_id=None,
        minimum_role=None,
        required_group_id=None,
        admin_password=password,
        ip=IP,
    )


async def delete(
    conn: Conn, actor: User, client: OAuthClient, password: str = PASSWORD
) -> bool:
    return await oidc_service.admin_delete_client(
        conn, actor.id, client.id, admin_password=password, ip=IP
    )


async def stored(conn: Conn, client: OAuthClient) -> OAuthClient | None:
    return await oidc_repo.get_oauth_client(conn, client.client_id)


async def grants_live(conn: Conn, tokens: Tokens) -> tuple[bool, bool]:
    """Whether the refresh token and the access token still work."""
    found = await oidc_repo.find_refresh_token(conn, digest(tokens.refresh))
    refresh = found is not None and found.live and not found.reused
    access = await oidc_service.userinfo(conn, tokens.access) is not None
    return refresh, access


async def failures(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM login_failures")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


# --- list and view ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_sees_every_client(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    other = await seed_client(db, name="Another app")

    found = await oidc_service.list_clients(db, admin.id)

    assert app in found and other in found


@pytest.mark.asyncio
async def test_the_admin_sees_one_client(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    assert await oidc_service.client_for_admin(db, admin.id, app.id) == app


@pytest.mark.asyncio
async def test_an_unknown_client_is_said_to_be_unknown(db: Conn, admin: User) -> None:
    with pytest.raises(oidc_service.UnknownClientError):
        await oidc_service.client_for_admin(db, admin.id, uuid.uuid7())


@pytest.mark.asyncio
async def test_a_member_may_not_list_or_view_clients(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await oidc_service.list_clients(db, alice.id)
    with pytest.raises(errors.NotAllowedError):
        await oidc_service.client_for_admin(db, alice.id, app.id)


@pytest.mark.asyncio
async def test_a_member_learns_nothing_about_unknown_clients(
    db: Conn, alice: User
) -> None:
    # Refused before the lookup: no telling which ids exist.
    with pytest.raises(errors.NotAllowedError):
        await oidc_service.client_for_admin(db, alice.id, uuid.uuid7())


@pytest.mark.asyncio
async def test_a_disabled_admin_may_not_list_clients(db: Conn, admin: User) -> None:
    await accounts_repo.set_user_status(db, admin.id, Status.DISABLED)

    with pytest.raises(errors.NotAllowedError):
        await oidc_service.list_clients(db, admin.id)


# --- create -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_creates_a_public_client(db: Conn, admin: User) -> None:
    client = await create(db, admin, first_party=True)

    assert client is not None
    assert await stored(db, client) == client
    assert client.client_type is ClientType.PUBLIC
    assert client.scopes == frozenset({"openid", "profile"})
    assert client.first_party
    cursor = await db.execute(
        "SELECT actor_id, ip, details FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_client_created' AND target_id = %s",
        [client.client_id],
    )
    assert await cursor.fetchall() == [
        (
            admin.id,
            IP,
            {"first_party": True, "redirect_uris": 1, "client_type": "public", **OPEN},
        )
    ]


@pytest.mark.asyncio
async def test_a_wrong_password_creates_nothing_and_counts_as_a_failure(
    db: Conn, admin: User
) -> None:
    assert await create(db, admin, password="wrong password!") is None

    assert await audit_count(db, "identity.oauth_client_created") == 0
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_guessing_the_password_while_creating_is_throttled(
    db: Conn, admin: User
) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert await create(db, admin, password="wrong password!") is None

    with pytest.raises(errors.TooManyAttemptsError):
        await create(db, admin)


@pytest.mark.asyncio
async def test_a_member_may_not_create_a_client(db: Conn, alice: User) -> None:
    with pytest.raises(errors.NotAllowedError):
        await create(db, alice)

    assert await audit_count(db, "identity.oauth_client_created") == 0


@pytest.mark.asyncio
async def test_the_admin_still_cannot_register_a_dangerous_redirect(
    db: Conn, admin: User
) -> None:
    # The same strict checks as the CLI: the page is no way around them.
    with pytest.raises(errors.InvalidInputError):
        await create(db, admin, redirect_uris=["https://evil.example/cb#x"])
    with pytest.raises(errors.InvalidInputError):
        await create(db, admin, redirect_uris=["http://localhost/cb"])

    assert await failures(db) == 0  # refused before the password is tried


# --- change -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_changes_a_client_but_never_its_id(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    second = "http://127.0.0.1:8765/callback"

    assert await update(db, admin, app, redirect_uris=[GOOD, second], first_party=True)

    changed = await stored(db, app)
    assert changed is not None
    assert (changed.id, changed.client_id) == (app.id, app.client_id)
    assert changed.name == "Proxmox VE"
    assert changed.redirect_uris == (GOOD, second)
    assert changed.first_party
    cursor = await db.execute(
        "SELECT actor_id, details FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_client_updated' AND target_id = %s",
        [app.client_id],
    )
    assert await cursor.fetchall() == [(admin.id, {"scopes_narrowed": False, **OPEN})]


@pytest.mark.asyncio
async def test_a_wrong_password_changes_nothing(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    assert not await update(db, admin, app, password="wrong password!")

    assert await stored(db, app) == app
    assert await audit_count(db, "identity.oauth_client_updated") == 0
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_a_member_may_not_change_a_client(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await update(db, alice, app, redirect_uris=["https://evil.example/cb"])

    assert await stored(db, app) == app


@pytest.mark.asyncio
async def test_changing_an_unknown_client_is_said_to_be_unknown(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    gone = await seed_client(db)
    await db.execute("DELETE FROM oauth_clients WHERE id = %s", [gone.id])

    with pytest.raises(oidc_service.UnknownClientError):
        await update(db, admin, gone)


@pytest.mark.asyncio
async def test_a_change_is_checked_like_a_new_client(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    with pytest.raises(errors.InvalidInputError):
        await update(db, admin, app, redirect_uris=["https://evil.example/\\cb"])
    with pytest.raises(errors.InvalidInputError):
        await update(db, admin, app, scopes=["profile"])  # no openid
    with pytest.raises(errors.InvalidInputError):
        await update(db, admin, app, name="")

    assert await stored(db, app) == app


@pytest.mark.asyncio
async def test_fewer_scopes_end_every_grant_of_the_client(
    db: Conn, admin: User, alice: User, app: OAuthClient
) -> None:
    # Otherwise a refresh family would keep a scope the client no longer has.
    tokens = await offline_tokens(db, alice, app)
    other = await seed_client(db, scopes=ALL_SCOPES)
    elsewhere = await offline_tokens(db, alice, other)

    assert await update(db, admin, app, scopes=["openid", "profile"])

    assert await grants_live(db, tokens) == (False, False)
    assert await grants_live(db, elsewhere) == (True, True)
    cursor = await db.execute(
        "SELECT details FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_client_updated'"
    )
    assert await cursor.fetchall() == [({"scopes_narrowed": True, **OPEN},)]


@pytest.mark.asyncio
async def test_the_same_or_more_scopes_keep_the_grants(
    db: Conn, admin: User, alice: User
) -> None:
    scopes = frozenset({"openid", "profile", "offline_access"})
    app = await seed_client(db, scopes=scopes)
    tokens = await offline_tokens(db, alice, app)

    assert await update(db, admin, app)  # adds email

    assert await grants_live(db, tokens) == (True, True)


@pytest.mark.asyncio
async def test_a_change_drops_the_codes_not_yet_exchanged(
    db: Conn, admin: User, alice: User, app: OAuthClient
) -> None:
    # A code may still point at a redirect URI that was just removed.
    await db.execute(
        "INSERT INTO authorization_codes (id, code_hash, client_id, user_id,"
        " redirect_uri, scope, nonce, code_challenge, auth_time, expires_at,"
        " created_at, updated_at) VALUES (%s, %s, %s, %s, %s, 'openid', 'n',"
        " repeat('a', 43), now(), now() + interval '60 seconds', now(), now())",
        [uuid.uuid7(), digest("code"), app.id, alice.id, GOOD],
    )

    assert await update(db, admin, app)

    cursor = await db.execute(
        "SELECT count(*) FROM authorization_codes WHERE client_id = %s", [app.id]
    )
    assert await cursor.fetchone() == (0,)


# --- delete -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_client_ends_all_of_its_access(
    db: Conn, admin: User, alice: User, app: OAuthClient
) -> None:
    tokens = await offline_tokens(db, alice, app)

    assert await delete(db, admin, app)

    assert await stored(db, app) is None
    assert await grants_live(db, tokens) == (False, False)
    cursor = await db.execute(
        "SELECT actor_id, ip FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_client_deleted' AND target_id = %s",
        [app.client_id],
    )
    assert await cursor.fetchall() == [(admin.id, IP)]


@pytest.mark.asyncio
async def test_a_wrong_password_deletes_nothing(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    assert not await delete(db, admin, app, "wrong password!")

    assert await stored(db, app) == app
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_a_member_may_not_delete_a_client(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await delete(db, alice, app)

    assert await stored(db, app) == app


@pytest.mark.asyncio
async def test_deleting_an_unknown_client_is_said_to_be_unknown(
    db: Conn, admin: User, app: OAuthClient
) -> None:
    assert await delete(db, admin, app)

    with pytest.raises(oidc_service.UnknownClientError):
        await delete(db, admin, app)
