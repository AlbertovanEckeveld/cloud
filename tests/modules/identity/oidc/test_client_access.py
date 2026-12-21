"""Apps bound to an organization: only its members (from a minimum role) get in.

Checked on every use, not only at login: someone who leaves the
organization loses the app at the next refresh or userinfo call.
"""

import ipaddress
import uuid
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import OAuthClient, Organization, Role, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply
from cloud.modules.identity.organizations import repo as organizations_repo
from cloud.modules.identity.permissions import role_at_least
from identity_support import seed_client, seed_organization, seed_user
from oidc_support import (
    OFFLINE,
    audit_count,
    authorize_as,
    body,
    error_of,
    exchange,
    fields,
    grant_for,
)

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.71")
ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})
GOOD = "https://app.example/callback"


async def with_session(conn: Conn, name: str, *, admin: bool = False) -> User:
    user = await seed_user(conn, name, platform_admin=admin)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


async def session_of(conn: Conn, user: User) -> str:
    result = await accounts_service.login(
        conn, user.username, PASSWORD, ip=IP, user_agent="t"
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    return await with_session(db, "alice")


@pytest_asyncio.fixture
async def family(db: Conn, alice: User) -> Organization:
    return await seed_organization(db, "family", {alice: Role.MEMBER})


@pytest_asyncio.fixture
async def app(db: Conn, family: Organization) -> OAuthClient:
    return await seed_client(db, scopes=ALL_SCOPES, organization=family)


def error_in(reply: OAuthReply) -> str:
    assert reply.location is not None
    query = parse_qs(urlsplit(reply.location).query)
    assert "code" not in query
    return query["error"][0]


async def codes(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM authorization_codes")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


# --- the role order -------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "minimum", "allowed"),
    [
        (Role.MEMBER, Role.MEMBER, True),
        (Role.MEMBER, Role.ADMIN, False),
        (Role.MEMBER, Role.OWNER, False),
        (Role.ADMIN, Role.MEMBER, True),
        (Role.ADMIN, Role.ADMIN, True),
        (Role.ADMIN, Role.OWNER, False),
        (Role.OWNER, Role.MEMBER, True),
        (Role.OWNER, Role.ADMIN, True),
        (Role.OWNER, Role.OWNER, True),
        (None, Role.MEMBER, False),
    ],
)
def test_a_role_is_at_least_the_ones_below_it(
    role: Role | None, minimum: Role, allowed: bool
) -> None:
    assert role_at_least(role, minimum) is allowed


# --- /authorize -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_member_gets_to_the_consent_page(
    db: Conn, alice: User, app: OAuthClient
) -> None:
    reply = await authorize_as(db, alice, await session_of(db, alice), app, "openid")

    assert isinstance(reply, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_someone_outside_the_organization_is_turned_away(
    db: Conn, app: OAuthClient
) -> None:
    bob = await with_session(db, "bob")

    reply = await authorize_as(db, bob, await session_of(db, bob), app, "openid")

    # Not even the consent page: there is nothing to agree to.
    assert isinstance(reply, OAuthReply)
    assert error_in(reply) == "access_denied"
    assert await codes(db) == 0
    cursor = await db.execute(
        "SELECT actor_id, outcome FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_access_denied' AND target_id = %s",
        [app.client_id],
    )
    assert await cursor.fetchall() == [(bob.id, "denied")]


@pytest.mark.asyncio
async def test_a_first_party_app_turns_outsiders_away_too(
    db: Conn, family: Organization
) -> None:
    # No consent page to stop at: the check must come before the code.
    app = await seed_client(db, first_party=True, organization=family)
    bob = await with_session(db, "bob")

    reply = await authorize_as(db, bob, await session_of(db, bob), app, "openid")

    assert isinstance(reply, OAuthReply)
    assert error_in(reply) == "access_denied"
    assert await codes(db) == 0


@pytest.mark.asyncio
async def test_a_member_of_another_organization_is_turned_away(
    db: Conn, app: OAuthClient
) -> None:
    bob = await with_session(db, "bob")
    await seed_organization(db, "neighbours", {bob: Role.OWNER})

    reply = await authorize_as(db, bob, await session_of(db, bob), app, "openid")

    assert isinstance(reply, OAuthReply)
    assert error_in(reply) == "access_denied"


@pytest.mark.asyncio
async def test_a_role_below_the_minimum_is_turned_away(
    db: Conn, alice: User, family: Organization
) -> None:
    app = await seed_client(db, organization=family, minimum_role=Role.ADMIN)

    reply = await authorize_as(db, alice, await session_of(db, alice), app, "openid")

    assert isinstance(reply, OAuthReply)
    assert error_in(reply) == "access_denied"


@pytest.mark.asyncio
async def test_an_app_for_everyone_lets_anyone_in(db: Conn) -> None:
    bob = await with_session(db, "bob")
    app = await seed_client(db)

    reply = await authorize_as(db, bob, await session_of(db, bob), app, "openid")

    assert isinstance(reply, oidc_service.ConsentNeeded)


# --- later uses -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_leaving_before_the_code_is_exchanged_gets_no_tokens(
    db: Conn, alice: User, family: Organization
) -> None:
    app = await seed_client(db, first_party=True, organization=family)
    grant = await grant_for(db, alice, await session_of(db, alice), app, "openid")
    await organizations_repo.delete_membership(db, family.id, alice.id)

    reply = await exchange(db, fields(app, grant))

    assert error_of(reply) == "invalid_grant"


@pytest.mark.asyncio
async def test_leaving_ends_the_refresh_family(
    db: Conn, alice: User, family: Organization
) -> None:
    app = await seed_client(
        db, first_party=True, scopes=ALL_SCOPES, organization=family
    )
    grant = await grant_for(db, alice, await session_of(db, alice), app, OFFLINE)
    tokens = body(await exchange(db, fields(app, grant)))
    refresh = str(tokens["refresh_token"])
    await organizations_repo.delete_membership(db, family.id, alice.id)

    reply = await exchange(
        db,
        [
            ("grant_type", "refresh_token"),
            ("refresh_token", refresh),
            ("client_id", app.client_id),
        ],
    )

    assert error_of(reply) == "invalid_grant"
    assert await audit_count(db, "identity.oauth_access_denied") == 1
    # Joining again does not bring the old family back.
    await organizations_repo.insert_membership(db, family.id, alice.id, Role.MEMBER)
    again = await exchange(
        db,
        [
            ("grant_type", "refresh_token"),
            ("refresh_token", refresh),
            ("client_id", app.client_id),
        ],
    )
    assert error_of(again) == "invalid_grant"


@pytest.mark.asyncio
async def test_a_lower_role_loses_userinfo(
    db: Conn, alice: User, family: Organization
) -> None:
    await organizations_repo.update_role(db, family.id, alice.id, Role.ADMIN)
    app = await seed_client(
        db, first_party=True, organization=family, minimum_role=Role.ADMIN
    )
    grant = await grant_for(db, alice, await session_of(db, alice), app, "openid")
    access = str(body(await exchange(db, fields(app, grant)))["access_token"])
    assert await oidc_service.userinfo(db, access) is not None

    await organizations_repo.update_role(db, family.id, alice.id, Role.MEMBER)

    assert await oidc_service.userinfo(db, access) is None


# --- the database guards the rule as well -----------------------------------------


@pytest.mark.asyncio
async def test_an_organization_with_apps_cannot_be_deleted(
    db: Conn, family: Organization, app: OAuthClient
) -> None:
    # SET NULL would quietly open the app to everyone.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        async with db.transaction():
            await db.execute("DELETE FROM organizations WHERE id = %s", [family.id])


@pytest.mark.asyncio
async def test_an_organization_without_a_role_is_refused_by_the_database(
    db: Conn, family: Organization, app: OAuthClient
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        async with db.transaction():
            await db.execute(
                "UPDATE oauth_clients SET minimum_role = NULL WHERE id = %s", [app.id]
            )


# --- the admin sets the rule ------------------------------------------------------


async def create(
    conn: Conn,
    actor: User,
    organization_id: uuid.UUID | None,
    minimum_role: Role | None,
) -> OAuthClient | None:
    created = await oidc_service.admin_create_client(
        conn,
        actor.id,
        name="Family photos",
        redirect_uris=[GOOD],
        scopes=["openid"],
        first_party=False,
        organization_id=organization_id,
        minimum_role=minimum_role,
        required_group_id=None,
        confidential=False,
        admin_password=PASSWORD,
        ip=IP,
    )
    return None if created is None else created.client


@pytest.mark.asyncio
async def test_the_admin_binds_a_new_app_to_an_organization(
    db: Conn, family: Organization
) -> None:
    root = await with_session(db, "root", admin=True)

    client = await create(db, root, family.id, Role.ADMIN)

    assert client is not None
    assert (client.organization_id, client.minimum_role) == (family.id, Role.ADMIN)
    assert await oidc_repo.get_oauth_client(db, client.client_id) == client
    cursor = await db.execute(
        "SELECT details->>'organization' FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.oauth_client_created'"
    )
    assert await cursor.fetchall() == [(str(family.id),)]


@pytest.mark.asyncio
async def test_the_rule_must_be_whole(db: Conn, family: Organization) -> None:
    root = await with_session(db, "root", admin=True)

    with pytest.raises(errors.InvalidInputError):
        await create(db, root, family.id, None)
    with pytest.raises(errors.InvalidInputError):
        await create(db, root, None, Role.MEMBER)


@pytest.mark.asyncio
async def test_an_unknown_organization_is_refused(db: Conn) -> None:
    root = await with_session(db, "root", admin=True)
    gone = await seed_organization(db, "gone")
    await db.execute("DELETE FROM organizations WHERE id = %s", [gone.id])

    with pytest.raises(errors.InvalidInputError):
        await create(db, root, gone.id, Role.MEMBER)


@pytest.mark.asyncio
async def test_the_admin_moves_an_app_to_everyone(db: Conn, app: OAuthClient) -> None:
    root = await with_session(db, "root", admin=True)

    assert await oidc_service.admin_update_client(
        db,
        root.id,
        app.id,
        name=app.name,
        redirect_uris=list(app.redirect_uris),
        scopes=sorted(app.scopes),
        first_party=False,
        organization_id=None,
        minimum_role=None,
        required_group_id=None,
        admin_password=PASSWORD,
        ip=IP,
    )

    changed = await oidc_repo.get_oauth_client(db, app.client_id)
    assert changed is not None
    assert (changed.organization_id, changed.minimum_role) == (None, None)
