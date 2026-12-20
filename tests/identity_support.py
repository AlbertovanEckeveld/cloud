"""Test helpers for identity: users without going through an admin."""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import repo
from cloud.modules.identity.models import Status, User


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
    await repo.insert_user(conn, user)
    return user
