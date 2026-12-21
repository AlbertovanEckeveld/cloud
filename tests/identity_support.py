"""Test helpers for identity: users without going through an admin."""

import hashlib
import secrets
import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import (
    ClientType,
    Group,
    OAuthClient,
    Organization,
    Role,
    Status,
    User,
)
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.organizations import repo as organizations_repo


async def seed_user(
    conn: AsyncConnection[TupleRow],
    username: str,
    *,
    platform_admin: bool = False,
    disabled: bool = False,
) -> User:
    """Inserts directly through the repo: tests need users before any admin."""
    user = User(
        id=uuid.uuid7(),
        username=username,
        display_name=username.title(),
        email=None,
        status=Status.DISABLED if disabled else Status.ACTIVE,
        is_platform_admin=platform_admin,
    )
    await accounts_repo.insert_user(conn, user)
    return user


async def seed_client(
    conn: AsyncConnection[TupleRow],
    *,
    redirect_uri: str = "https://app.example/callback",
    scopes: frozenset[str] = frozenset({"openid", "profile", "email"}),
    first_party: bool = False,
    name: str = "Testapp",
    organization: Organization | None = None,
    minimum_role: Role = Role.MEMBER,
    secret: str | None = None,
    required_group: Group | None = None,
) -> OAuthClient:
    """Inserted directly; open to everyone unless an organization is given.

    Public, unless a secret is given: then confidential, with its hash.
    """
    client = OAuthClient(
        id=uuid.uuid7(),
        client_id=secrets.token_urlsafe(16),
        name=name,
        client_type=ClientType.PUBLIC if secret is None else ClientType.CONFIDENTIAL,
        redirect_uris=(redirect_uri,),
        scopes=scopes,
        first_party=first_party,
        organization_id=None if organization is None else organization.id,
        minimum_role=None if organization is None else minimum_role,
        required_group_id=None if required_group is None else required_group.id,
    )
    secret_hash = (
        None if secret is None else hashlib.sha256(secret.encode()).hexdigest()
    )
    await oidc_repo.insert_oauth_client(conn, client, secret_hash)
    return client


async def seed_organization(
    conn: AsyncConnection[TupleRow],
    slug: str,
    members: dict[User, Role] | None = None,
) -> Organization:
    organization = Organization(id=uuid.uuid7(), slug=slug, name=slug.title())
    await organizations_repo.insert_organization(conn, organization)
    for user, role in (members or {}).items():
        await organizations_repo.insert_membership(conn, organization.id, user.id, role)
    return organization
