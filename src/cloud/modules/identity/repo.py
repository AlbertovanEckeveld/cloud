"""Identity SQL only: no rules, no authorization (that is service.py)."""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import Organization, Role, Status, User

type Conn = AsyncConnection[TupleRow]


async def insert_user(conn: Conn, user: User) -> None:
    await conn.execute(
        "INSERT INTO users (id, username, display_name, email, status,"
        " is_platform_admin, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, now(), now())",
        [
            user.id,
            user.username,
            user.display_name,
            user.email,
            user.status.value,
            user.is_platform_admin,
        ],
    )


async def get_user(conn: Conn, user_id: uuid.UUID) -> User | None:
    cursor = await conn.execute(
        "SELECT id, username, display_name, email, status, is_platform_admin"
        " FROM users WHERE id = %s",
        [user_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return User(
        id=row[0],
        username=row[1],
        display_name=row[2],
        email=row[3],
        status=Status(row[4]),
        is_platform_admin=row[5],
    )


async def get_user_by_username(conn: Conn, username: str) -> User | None:
    cursor = await conn.execute("SELECT id FROM users WHERE username = %s", [username])
    row = await cursor.fetchone()
    return None if row is None else await get_user(conn, row[0])


async def platform_admin_exists(conn: Conn) -> bool:
    cursor = await conn.execute("SELECT 1 FROM users WHERE is_platform_admin LIMIT 1")
    return await cursor.fetchone() is not None


async def lock_bootstrap(conn: Conn) -> None:
    """Serialize admin bootstraps until commit, so only one can succeed."""
    await conn.execute("SELECT pg_advisory_xact_lock(727003)")


async def get_password_hash(conn: Conn, user_id: uuid.UUID) -> str | None:
    cursor = await conn.execute(
        "SELECT hash FROM password_credentials WHERE user_id = %s", [user_id]
    )
    row = await cursor.fetchone()
    return None if row is None else str(row[0])


async def set_password_hash(conn: Conn, user_id: uuid.UUID, password_hash: str) -> None:
    await conn.execute(
        "INSERT INTO password_credentials (id, user_id, hash, created_at, updated_at)"
        " VALUES (%s, %s, %s, now(), now())"
        " ON CONFLICT (user_id) DO UPDATE SET hash = EXCLUDED.hash",
        [uuid.uuid7(), user_id, password_hash],
    )


async def insert_organization(conn: Conn, organization: Organization) -> None:
    await conn.execute(
        "INSERT INTO organizations (id, slug, name, created_at, updated_at)"
        " VALUES (%s, %s, %s, now(), now())",
        [organization.id, organization.slug, organization.name],
    )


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
