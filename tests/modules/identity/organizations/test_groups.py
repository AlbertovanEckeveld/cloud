"""Groups inside one organization: its owners and admins manage them.

The database itself keeps a group and its members in one organization:
someone from elsewhere can never be put in, and leaving the organization
leaves its groups too.
"""

import uuid

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.models import Group, Organization, Role, User
from cloud.modules.identity.organizations import repo as organizations_repo
from cloud.modules.identity.organizations import service as organizations_service
from identity_support import seed_organization, seed_user
from oidc_support import audit_count

type Conn = AsyncConnection[TupleRow]


@pytest_asyncio.fixture
async def owner(db: Conn) -> User:
    return await seed_user(db, "olivia")


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    return await seed_user(db, "adam")


@pytest_asyncio.fixture
async def member(db: Conn) -> User:
    return await seed_user(db, "mia")


@pytest_asyncio.fixture
async def outsider(db: Conn) -> User:
    return await seed_user(db, "otto")


@pytest_asyncio.fixture
async def family(db: Conn, owner: User, admin: User, member: User) -> Organization:
    return await seed_organization(
        db, "family", {owner: Role.OWNER, admin: Role.ADMIN, member: Role.MEMBER}
    )


async def names(conn: Conn, actor: User, organization: Organization) -> list[str]:
    found = await organizations_service.list_groups(conn, actor.id, organization.id)
    return [g.group.name for g in found]


async def members_of(
    conn: Conn, actor: User, organization: Organization, group: Group
) -> list[str]:
    for found in await organizations_service.list_groups(
        conn, actor.id, organization.id
    ):
        if found.group.id == group.id:
            return [m.username for m in found.members]
    raise AssertionError("no such group")


# --- create and delete -------------------------------------------------------------


@pytest.mark.parametrize("who", ["owner", "admin"])
@pytest.mark.asyncio
async def test_owners_and_admins_create_groups(
    db: Conn, family: Organization, who: str, request: pytest.FixtureRequest
) -> None:
    actor: User = request.getfixturevalue(who)

    group = await organizations_service.create_group(
        db, actor.id, family.id, "proxmox-admins"
    )

    assert (group.organization_id, group.name) == (family.id, "proxmox-admins")
    assert await names(db, actor, family) == ["proxmox-admins"]
    assert await audit_count(db, "identity.group_created") == 1


@pytest.mark.asyncio
async def test_a_member_cannot_create_a_group(
    db: Conn, family: Organization, member: User
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.create_group(db, member.id, family.id, "mine")


@pytest.mark.asyncio
async def test_an_outsider_cannot_create_or_list_groups(
    db: Conn, family: Organization, outsider: User
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.create_group(db, outsider.id, family.id, "mine")
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.list_groups(db, outsider.id, family.id)


@pytest.mark.parametrize("name", ["", "a", "Admins", "admins!", "-x", "a" * 41])
@pytest.mark.asyncio
async def test_a_group_name_is_a_short_plain_name(
    db: Conn, family: Organization, owner: User, name: str
) -> None:
    # It goes into tokens, and apps such as Proxmox use it as a group name.
    with pytest.raises(errors.InvalidInputError):
        await organizations_service.create_group(db, owner.id, family.id, name)


@pytest.mark.asyncio
async def test_a_name_is_unique_within_its_organization_only(
    db: Conn, family: Organization, owner: User
) -> None:
    await organizations_service.create_group(db, owner.id, family.id, "kids")
    with pytest.raises(errors.ConflictError):
        await organizations_service.create_group(db, owner.id, family.id, "kids")

    neighbours = await seed_organization(db, "neighbours", {owner: Role.OWNER})
    await organizations_service.create_group(db, owner.id, neighbours.id, "kids")


@pytest.mark.asyncio
async def test_deleting_a_group_removes_its_memberships(
    db: Conn, family: Organization, owner: User, member: User
) -> None:
    group = await organizations_service.create_group(db, owner.id, family.id, "kids")
    await organizations_service.add_group_member(
        db, owner.id, family.id, group.id, member.id
    )

    await organizations_service.delete_group(db, owner.id, family.id, group.id)

    assert await names(db, owner, family) == []
    cursor = await db.execute("SELECT count(*) FROM group_memberships")
    assert await cursor.fetchone() == (0,)
    assert await audit_count(db, "identity.group_deleted") == 1


@pytest.mark.asyncio
async def test_a_group_of_another_organization_cannot_be_deleted(
    db: Conn, family: Organization, owner: User, outsider: User
) -> None:
    # The owner of family names a group of the neighbours: refused.
    neighbours = await seed_organization(db, "neighbours", {outsider: Role.OWNER})
    theirs = await organizations_service.create_group(
        db, outsider.id, neighbours.id, "kids"
    )

    with pytest.raises(errors.InvalidInputError):
        await organizations_service.delete_group(db, owner.id, family.id, theirs.id)

    assert await names(db, outsider, neighbours) == ["kids"]


# --- members -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_are_added_and_removed(
    db: Conn, family: Organization, admin: User, member: User
) -> None:
    group = await organizations_service.create_group(db, admin.id, family.id, "kids")

    await organizations_service.add_group_member(
        db, admin.id, family.id, group.id, member.id
    )
    assert await members_of(db, member, family, group) == ["mia"]

    await organizations_service.remove_group_member(
        db, admin.id, family.id, group.id, member.id
    )
    assert await members_of(db, member, family, group) == []
    assert await audit_count(db, "identity.group_member_added") == 1
    assert await audit_count(db, "identity.group_member_removed") == 1


@pytest.mark.asyncio
async def test_someone_outside_the_organization_cannot_be_added(
    db: Conn, family: Organization, owner: User, outsider: User
) -> None:
    group = await organizations_service.create_group(db, owner.id, family.id, "kids")

    with pytest.raises(errors.InvalidInputError):
        await organizations_service.add_group_member(
            db, owner.id, family.id, group.id, outsider.id
        )


@pytest.mark.asyncio
async def test_adding_twice_is_a_conflict(
    db: Conn, family: Organization, owner: User, member: User
) -> None:
    group = await organizations_service.create_group(db, owner.id, family.id, "kids")
    await organizations_service.add_group_member(
        db, owner.id, family.id, group.id, member.id
    )

    with pytest.raises(errors.ConflictError):
        await organizations_service.add_group_member(
            db, owner.id, family.id, group.id, member.id
        )


@pytest.mark.asyncio
async def test_a_member_cannot_add_themselves(
    db: Conn, family: Organization, owner: User, member: User
) -> None:
    group = await organizations_service.create_group(
        db, owner.id, family.id, "proxmox-admins"
    )

    with pytest.raises(errors.NotAllowedError):
        await organizations_service.add_group_member(
            db, member.id, family.id, group.id, member.id
        )


@pytest.mark.asyncio
async def test_leaving_the_organization_leaves_its_groups(
    db: Conn, family: Organization, owner: User, member: User
) -> None:
    group = await organizations_service.create_group(db, owner.id, family.id, "kids")
    await organizations_service.add_group_member(
        db, owner.id, family.id, group.id, member.id
    )

    await organizations_service.remove_member(db, member.id, family.id, member.id)

    assert await members_of(db, owner, family, group) == []


@pytest.mark.asyncio
async def test_the_database_refuses_a_member_from_another_organization(
    db: Conn, family: Organization, owner: User, outsider: User
) -> None:
    # Even past the service: the keys tie group and member to one organization.
    neighbours = await seed_organization(db, "neighbours", {outsider: Role.OWNER})
    group = await organizations_service.create_group(db, owner.id, family.id, "kids")

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        async with db.transaction():
            await db.execute(
                "INSERT INTO group_memberships"
                " (id, organization_id, group_id, user_id, created_at, updated_at)"
                " VALUES (%s, %s, %s, %s, now(), now())",
                [uuid.uuid7(), neighbours.id, group.id, outsider.id],
            )


@pytest.mark.asyncio
async def test_a_users_groups_are_listed_per_organization(
    db: Conn, family: Organization, owner: User, member: User
) -> None:
    kids = await organizations_service.create_group(db, owner.id, family.id, "kids")
    await organizations_service.create_group(db, owner.id, family.id, "parents")
    await organizations_service.add_group_member(
        db, owner.id, family.id, kids.id, member.id
    )

    assert await organizations_repo.group_names(db, family.id, member.id) == ["kids"]
    assert await organizations_repo.group_names(db, family.id, owner.id) == []
