"""Helpers for tests of the admin and organization pages."""

import uuid

from psycopg import AsyncConnection

from cloud.core.config import Secret
from cloud.modules.identity.accounts import repo as accounts_repo
from web_support import Client, csrf_from


async def user_id(url: Secret, name: str) -> uuid.UUID:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        user = await accounts_repo.get_user_by_username(conn, name)
    assert user is not None
    return user.id


async def status_of(url: Secret, name: str) -> str:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        user = await accounts_repo.get_user_by_username(conn, name)
    assert user is not None
    return user.status.value


async def denied_events(url: Secret, actor: uuid.UUID) -> list[str]:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        cursor = await conn.execute(
            "SELECT details->>'attempted' FROM audit_events"
            " WHERE actor_id = %s AND outcome = 'denied' ORDER BY id",
            [actor],
        )
        return [row[0] for row in await cursor.fetchall()]


async def as_admin(client: Client, admin_name: str) -> str:
    """Log in as the admin; the CSRF token of the users page."""
    await client.login(admin_name)
    page = await client.get("/admin/users")
    assert page.status == 200
    return await csrf_from(page)
