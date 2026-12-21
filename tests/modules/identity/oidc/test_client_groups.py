"""Groups for apps: the `groups` claim, and a group an app can require.

Only an app of an organization gets groups, and only that organization's:
the names of one tenant never reach the apps of another.
"""

import base64
import ipaddress
import json
import uuid

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import (
    Group,
    OAuthClient,
    Organization,
    Role,
    User,
)
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply, discovery_document
from cloud.modules.identity.organizations import repo as organizations_repo
from cloud.modules.identity.organizations import service as organizations_service
from identity_support import seed_client, seed_organization, seed_user
from oidc_support import (
    OFFLINE,
    authorize_as,
    body,
    error_of,
    exchange,
    fields,
    grant_for,
)

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.95")
WITH_GROUPS = frozenset({"openid", "profile", "groups", "offline_access"})
GOOD = "https://app.example/callback"


async def with_password(conn: Conn, name: str, *, admin: bool = False) -> User:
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
    return await with_password(db, "alice")


@pytest_asyncio.fixture
async def family(db: Conn, alice: User) -> Organization:
    return await seed_organization(db, "family", {alice: Role.OWNER})


async def new_group(conn: Conn, organization: Organization, name: str) -> Group:
    group = Group(uuid.uuid7(), organization.id, name)
    await organizations_repo.insert_group(conn, group)
    return group


async def join(conn: Conn, group: Group, user: User) -> None:
    await organizations_repo.insert_group_membership(
        conn, group.organization_id, group.id, user.id
    )


def id_token_claims(tokens: dict[str, object]) -> dict[str, object]:
    payload = str(tokens["id_token"]).split(".")[1]
    found = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert isinstance(found, dict)
    return found


async def tokens_for(
    conn: Conn, user: User, client: OAuthClient, scope: str
) -> dict[str, object]:
    grant = await grant_for(conn, user, await session_of(conn, user), client, scope)
    reply = await exchange(conn, fields(client, grant))
    assert reply.status == 200, reply.body
    return body(reply)


# --- the claim -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_groups_claim_lists_the_users_groups_of_the_apps_organization(
    db: Conn, alice: User, family: Organization
) -> None:
    admins = await new_group(db, family, "proxmox-admins")
    await new_group(db, family, "kids")
    await join(db, admins, alice)
    neighbours = await seed_organization(db, "neighbours", {alice: Role.MEMBER})
    await join(db, await new_group(db, neighbours, "secret-club"), alice)
    app = await seed_client(
        db, first_party=True, scopes=WITH_GROUPS, organization=family
    )

    tokens = await tokens_for(db, alice, app, "openid groups")

    assert id_token_claims(tokens)["groups"] == ["proxmox-admins"]
    claims = await oidc_service.userinfo(db, str(tokens["access_token"]))
    assert claims is not None and claims["groups"] == ["proxmox-admins"]


@pytest.mark.asyncio
async def test_without_the_scope_there_is_no_groups_claim(
    db: Conn, alice: User, family: Organization
) -> None:
    await join(db, await new_group(db, family, "kids"), alice)
    app = await seed_client(
        db, first_party=True, scopes=WITH_GROUPS, organization=family
    )

    tokens = await tokens_for(db, alice, app, "openid profile")

    assert "groups" not in id_token_claims(tokens)


@pytest.mark.asyncio
async def test_no_groups_is_an_empty_list(
    db: Conn, alice: User, family: Organization
) -> None:
    app = await seed_client(
        db, first_party=True, scopes=WITH_GROUPS, organization=family
    )

    tokens = await tokens_for(db, alice, app, "openid groups")

    assert id_token_claims(tokens)["groups"] == []


@pytest.mark.asyncio
async def test_an_app_for_everyone_never_gets_groups(
    db: Conn, alice: User, family: Organization
) -> None:
    # Even if one slipped past the admin page: no organization, no groups.
    await join(db, await new_group(db, family, "kids"), alice)
    app = await seed_client(db, first_party=True, scopes=WITH_GROUPS)

    tokens = await tokens_for(db, alice, app, "openid groups")

    assert id_token_claims(tokens).get("groups", []) == []


def test_discovery_names_the_scope_and_the_claim() -> None:
    document = discovery_document("https://cloud.example")

    scopes, claims = document["scopes_supported"], document["claims_supported"]
    assert isinstance(scopes, list) and "groups" in scopes
    assert isinstance(claims, list) and "groups" in claims


# --- a required group ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_members_of_the_required_group_get_in(
    db: Conn, alice: User, family: Organization
) -> None:
    admins = await new_group(db, family, "proxmox-admins")
    app = await seed_client(db, organization=family, required_group=admins)

    outside = await authorize_as(db, alice, await session_of(db, alice), app, "openid")
    await join(db, admins, alice)
    inside = await authorize_as(db, alice, await session_of(db, alice), app, "openid")

    assert isinstance(outside, OAuthReply) and outside.location is not None
    assert "error=access_denied" in outside.location
    assert isinstance(inside, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_leaving_the_required_group_ends_the_refresh_family(
    db: Conn, alice: User, family: Organization
) -> None:
    admins = await new_group(db, family, "proxmox-admins")
    await join(db, admins, alice)
    app = await seed_client(
        db,
        first_party=True,
        scopes=WITH_GROUPS,
        organization=family,
        required_group=admins,
    )
    tokens = await tokens_for(db, alice, app, OFFLINE)
    await organizations_repo.delete_group_membership(db, family.id, admins.id, alice.id)

    reply = await exchange(
        db,
        [
            ("grant_type", "refresh_token"),
            ("refresh_token", str(tokens["refresh_token"])),
            ("client_id", app.client_id),
        ],
    )

    assert error_of(reply) == "invalid_grant"
    assert await oidc_service.userinfo(db, str(tokens["access_token"])) is None


@pytest.mark.asyncio
async def test_a_group_an_app_requires_cannot_be_deleted(
    db: Conn, alice: User, family: Organization
) -> None:
    # Deleting it would quietly open the app to the whole organization.
    admins = await new_group(db, family, "proxmox-admins")
    await seed_client(db, organization=family, required_group=admins)

    with pytest.raises(errors.ConflictError):
        await organizations_service.delete_group(db, alice.id, family.id, admins.id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        async with db.transaction():
            await db.execute("DELETE FROM groups WHERE id = %s", [admins.id])


# --- the admin sets it ---------------------------------------------------------------


async def create(
    conn: Conn,
    actor: User,
    *,
    organization: Organization | None,
    scopes: list[str],
    group: Group | None = None,
) -> OAuthClient | None:
    created = await oidc_service.admin_create_client(
        conn,
        actor.id,
        name="Proxmox",
        redirect_uris=[GOOD],
        scopes=scopes,
        first_party=False,
        organization_id=None if organization is None else organization.id,
        minimum_role=None if organization is None else Role.MEMBER,
        required_group_id=None if group is None else group.id,
        confidential=False,
        admin_password=PASSWORD,
        ip=IP,
    )
    return None if created is None else created.client


@pytest.mark.asyncio
async def test_the_admin_requires_a_group_of_the_apps_organization(
    db: Conn, family: Organization
) -> None:
    root = await with_password(db, "root", admin=True)
    admins = await new_group(db, family, "proxmox-admins")

    client = await create(
        db, root, organization=family, scopes=["openid", "groups"], group=admins
    )

    assert client is not None and client.required_group_id == admins.id
    assert await oidc_repo.get_oauth_client(db, client.client_id) == client


@pytest.mark.asyncio
async def test_a_group_of_another_organization_is_refused(
    db: Conn, alice: User, family: Organization
) -> None:
    root = await with_password(db, "root", admin=True)
    neighbours = await seed_organization(db, "neighbours", {alice: Role.MEMBER})
    theirs = await new_group(db, neighbours, "kids")

    with pytest.raises(errors.InvalidInputError):
        await create(db, root, organization=family, scopes=["openid"], group=theirs)
    with pytest.raises(errors.InvalidInputError):
        await create(db, root, organization=None, scopes=["openid"], group=theirs)


@pytest.mark.asyncio
async def test_an_app_for_everyone_cannot_have_the_groups_scope(db: Conn) -> None:
    root = await with_password(db, "root", admin=True)

    with pytest.raises(errors.InvalidInputError):
        await create(db, root, organization=None, scopes=["openid", "groups"])
