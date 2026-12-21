"""Organizations: created by a platform admin, seen by their members."""

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.models import Membership, Role, User
from cloud.modules.identity.organizations import service as organizations_service
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    return await seed_user(db, "root", platform_admin=True)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


async def create(conn: Conn, actor: User, slug: str, owner: str) -> object:
    return await organizations_service.create_organization_with_owner(
        conn, actor.id, slug=slug, name=slug.title(), owner_username=owner
    )


# --- creating -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_creates_an_organization_for_an_owner_by_username(
    db: Conn, admin: User, alice: User
) -> None:
    org = await organizations_service.create_organization_with_owner(
        db, admin.id, slug="gezin", name="Ons gezin", owner_username="Alice"
    )

    assert await organizations_service.my_organizations(db, alice.id) == [
        Membership(organization=org, role=Role.OWNER)
    ]


@pytest.mark.asyncio
async def test_an_unknown_owner_is_refused(db: Conn, admin: User) -> None:
    with pytest.raises(errors.UnknownUserError):
        await create(db, admin, "gezin", "nobody")


@pytest.mark.asyncio
async def test_a_member_cannot_create_an_organization(db: Conn, alice: User) -> None:
    with pytest.raises(errors.NotAllowedError):
        await create(db, alice, "gezin", "alice")


@pytest.mark.asyncio
async def test_a_member_learns_nothing_about_usernames(db: Conn, alice: User) -> None:
    # Refused before the username is looked up: the same answer either way.
    with pytest.raises(errors.NotAllowedError):
        await create(db, alice, "gezin", "nobody")


@pytest.mark.asyncio
async def test_an_overlong_owner_name_is_refused(db: Conn, admin: User) -> None:
    with pytest.raises(errors.UnknownUserError):
        await create(db, admin, "gezin", "a" * 10_000)


# --- listing ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_lists_every_organization_by_slug(
    db: Conn, admin: User, alice: User
) -> None:
    await create(db, admin, "zz-team", "alice")
    await create(db, admin, "aa-gezin", "alice")

    slugs = [
        o.slug for o in await organizations_service.list_organizations(db, admin.id)
    ]

    assert "aa-gezin" in slugs and "zz-team" in slugs
    assert slugs == sorted(slugs)


@pytest.mark.asyncio
async def test_a_member_cannot_list_every_organization(db: Conn, alice: User) -> None:
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.list_organizations(db, alice.id)


@pytest.mark.asyncio
async def test_a_user_sees_only_their_own_organizations(
    db: Conn, admin: User, alice: User
) -> None:
    await seed_user(db, "bob")
    await create(db, admin, "gezin", "alice")
    await create(db, admin, "werk", "bob")

    mine = await organizations_service.my_organizations(db, alice.id)

    assert [m.organization.slug for m in mine] == ["gezin"]


@pytest.mark.asyncio
async def test_a_user_without_organizations_sees_none(db: Conn, alice: User) -> None:
    assert await organizations_service.my_organizations(db, alice.id) == []
