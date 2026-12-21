"""SQL for organizations, memberships and groups; no rules."""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    Group,
    Member,
    Membership,
    Organization,
    Role,
)

type Conn = AsyncConnection[TupleRow]


async def insert_organization(conn: Conn, organization: Organization) -> None:
    await conn.execute(
        "INSERT INTO organizations (id, slug, name, created_at, updated_at)"
        " VALUES (%s, %s, %s, now(), now())",
        [organization.id, organization.slug, organization.name],
    )


async def list_organizations(conn: Conn) -> list[Organization]:
    cursor = await conn.execute(
        "SELECT id, slug, name FROM organizations ORDER BY slug"
    )
    return [
        Organization(id=r[0], slug=r[1], name=r[2]) for r in await cursor.fetchall()
    ]


async def list_memberships(conn: Conn, user_id: uuid.UUID) -> list[Membership]:
    cursor = await conn.execute(
        "SELECT o.id, o.slug, o.name, m.role FROM organization_memberships m"
        " JOIN organizations o ON o.id = m.organization_id"
        " WHERE m.user_id = %s ORDER BY o.slug",
        [user_id],
    )
    return [
        Membership(
            organization=Organization(id=r[0], slug=r[1], name=r[2]), role=Role(r[3])
        )
        for r in await cursor.fetchall()
    ]


async def organization_exists(conn: Conn, organization_id: uuid.UUID) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM organizations WHERE id = %s", [organization_id]
    )
    return await cursor.fetchone() is not None


async def get_organization_by_slug(conn: Conn, slug: str) -> Organization | None:
    cursor = await conn.execute(
        "SELECT id, slug, name FROM organizations WHERE slug = %s", [slug]
    )
    row = await cursor.fetchone()
    return None if row is None else Organization(id=row[0], slug=row[1], name=row[2])


async def list_members(conn: Conn, organization_id: uuid.UUID) -> list[Member]:
    cursor = await conn.execute(
        "SELECT u.id, u.username, u.display_name, m.role"
        " FROM organization_memberships m JOIN users u ON u.id = m.user_id"
        " WHERE m.organization_id = %s ORDER BY u.username",
        [organization_id],
    )
    return [Member(r[0], r[1], r[2], Role(r[3])) for r in await cursor.fetchall()]


async def lock_organization(conn: Conn, organization_id: uuid.UUID) -> bool:
    """Lock the organization's row until commit; False if it does not exist.

    Every membership change takes this lock first, so checks like "is this
    the last owner?" cannot race with a concurrent change.
    """
    cursor = await conn.execute(
        "SELECT 1 FROM organizations WHERE id = %s FOR UPDATE", [organization_id]
    )
    return await cursor.fetchone() is not None


async def get_role(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID
) -> Role | None:
    cursor = await conn.execute(
        "SELECT role FROM organization_memberships"
        " WHERE organization_id = %s AND user_id = %s",
        [organization_id, user_id],
    )
    row = await cursor.fetchone()
    return None if row is None else Role(row[0])


async def count_owners(conn: Conn, organization_id: uuid.UUID) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM organization_memberships"
        " WHERE organization_id = %s AND role = 'owner'",
        [organization_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def insert_membership(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID, role: Role
) -> None:
    await conn.execute(
        "INSERT INTO organization_memberships"
        " (id, organization_id, user_id, role, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, now(), now())",
        [uuid.uuid7(), organization_id, user_id, role.value],
    )


async def update_role(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID, role: Role
) -> None:
    await conn.execute(
        "UPDATE organization_memberships SET role = %s"
        " WHERE organization_id = %s AND user_id = %s",
        [role.value, organization_id, user_id],
    )


async def delete_membership(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    await conn.execute(
        "DELETE FROM organization_memberships"
        " WHERE organization_id = %s AND user_id = %s",
        [organization_id, user_id],
    )


async def insert_group(conn: Conn, group: Group) -> None:
    await conn.execute(
        "INSERT INTO groups (id, organization_id, name, created_at, updated_at)"
        " VALUES (%s, %s, %s, now(), now())",
        [group.id, group.organization_id, group.name],
    )


async def get_group(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID
) -> Group | None:
    # The organization in the WHERE clause: a group id from elsewhere is unknown.
    cursor = await conn.execute(
        "SELECT id, organization_id, name FROM groups"
        " WHERE organization_id = %s AND id = %s",
        [organization_id, group_id],
    )
    row = await cursor.fetchone()
    return (
        None if row is None else Group(id=row[0], organization_id=row[1], name=row[2])
    )


async def delete_group(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID
) -> None:
    await conn.execute(
        "DELETE FROM groups WHERE organization_id = %s AND id = %s",
        [organization_id, group_id],
    )


async def list_groups(conn: Conn, organization_id: uuid.UUID) -> list[Group]:
    cursor = await conn.execute(
        "SELECT id, organization_id, name FROM groups"
        " WHERE organization_id = %s ORDER BY name",
        [organization_id],
    )
    return [Group(r[0], r[1], r[2]) for r in await cursor.fetchall()]


async def list_group_members(
    conn: Conn, organization_id: uuid.UUID
) -> list[tuple[uuid.UUID, Member]]:
    """Every (group id, member) pair of the organization."""
    cursor = await conn.execute(
        "SELECT g.group_id, u.id, u.username, u.display_name, m.role"
        " FROM group_memberships g"
        " JOIN organization_memberships m"
        " ON m.organization_id = g.organization_id AND m.user_id = g.user_id"
        " JOIN users u ON u.id = g.user_id"
        " WHERE g.organization_id = %s ORDER BY u.username",
        [organization_id],
    )
    return [
        (r[0], Member(r[1], r[2], r[3], Role(r[4]))) for r in await cursor.fetchall()
    ]


async def insert_group_membership(
    conn: Conn,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    await conn.execute(
        "INSERT INTO group_memberships"
        " (id, organization_id, group_id, user_id, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, now(), now())",
        [uuid.uuid7(), organization_id, group_id, user_id],
    )


async def delete_group_membership(
    conn: Conn,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    cursor = await conn.execute(
        "DELETE FROM group_memberships"
        " WHERE organization_id = %s AND group_id = %s AND user_id = %s",
        [organization_id, group_id, user_id],
    )
    return cursor.rowcount > 0


async def in_group(
    conn: Conn,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM group_memberships"
        " WHERE organization_id = %s AND group_id = %s AND user_id = %s",
        [organization_id, group_id, user_id],
    )
    return await cursor.fetchone() is not None


async def group_required_by_a_client(conn: Conn, group_id: uuid.UUID) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM oauth_clients WHERE required_group_id = %s LIMIT 1", [group_id]
    )
    return await cursor.fetchone() is not None


async def list_all_groups(conn: Conn) -> list[Group]:
    """For the platform admin's client pages: every organization's groups."""
    cursor = await conn.execute(
        "SELECT id, organization_id, name FROM groups ORDER BY organization_id, name"
    )
    return [Group(r[0], r[1], r[2]) for r in await cursor.fetchall()]


async def group_names(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[str]:
    """The names of the user's groups in this one organization."""
    cursor = await conn.execute(
        "SELECT g.name FROM group_memberships m JOIN groups g ON g.id = m.group_id"
        " WHERE m.organization_id = %s AND m.user_id = %s ORDER BY g.name",
        [organization_id, user_id],
    )
    return [r[0] for r in await cursor.fetchall()]
