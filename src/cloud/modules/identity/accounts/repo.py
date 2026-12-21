"""SQL for users, sessions and login failures; no rules."""

import uuid
from datetime import datetime, timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    Status,
    User,
)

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
    return None if row is None else user_from_row(row)


async def list_users(conn: Conn) -> list[User]:
    cursor = await conn.execute(
        "SELECT id, username, display_name, email, status, is_platform_admin"
        " FROM users ORDER BY username"
    )
    return [user_from_row(row) for row in await cursor.fetchall()]


def user_from_row(row: TupleRow) -> User:
    return User(
        id=row[0],
        username=row[1],
        display_name=row[2],
        email=row[3],
        status=Status(row[4]),
        is_platform_admin=row[5],
    )


async def set_user_status(conn: Conn, user_id: uuid.UUID, status: Status) -> None:
    await conn.execute(
        "UPDATE users SET status = %s WHERE id = %s", [status.value, user_id]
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


async def insert_session(
    conn: Conn,
    user_id: uuid.UUID,
    token_hash: bytes,
    ip: IPv4Address | IPv6Address | None,
    user_agent: str,
    lifetime: timedelta,
) -> None:
    await conn.execute(
        "INSERT INTO sessions (id, user_id, token_hash, ip, user_agent,"
        " last_seen_at, expires_at, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, now(), now() + %s, now(), now())",
        [uuid.uuid7(), user_id, token_hash, ip, user_agent, lifetime],
    )


async def find_active_session(
    conn: Conn, token_hash: bytes, idle_timeout: timedelta
) -> tuple[uuid.UUID, uuid.UUID, timedelta] | None:
    """(session id, user id, time since last use) of a usable session.

    Usable: not revoked, not past its absolute lifetime, not idle too long,
    and its user is active.
    """
    cursor = await conn.execute(
        "SELECT s.id, s.user_id, now() - s.last_seen_at FROM sessions s"
        " JOIN users u ON u.id = s.user_id"
        " WHERE s.token_hash = %s AND s.revoked_at IS NULL"
        " AND s.expires_at > now() AND s.last_seen_at > now() - %s"
        " AND u.status = 'active'",
        [token_hash, idle_timeout],
    )
    row = await cursor.fetchone()
    return None if row is None else (row[0], row[1], row[2])


async def touch_session(conn: Conn, session_id: uuid.UUID) -> None:
    await conn.execute(
        "UPDATE sessions SET last_seen_at = now() WHERE id = %s", [session_id]
    )


async def revoke_session(conn: Conn, token_hash: bytes) -> uuid.UUID | None:
    """Revoke one session; returns its user id, or None if there was none."""
    cursor = await conn.execute(
        "UPDATE sessions SET revoked_at = now()"
        " WHERE token_hash = %s AND revoked_at IS NULL RETURNING user_id",
        [token_hash],
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]


async def purge_sessions(conn: Conn) -> None:
    # A revoked or expired session can never be used again: nothing to keep.
    await conn.execute(
        "DELETE FROM sessions WHERE expires_at <= now() OR revoked_at IS NOT NULL"
    )


async def revoke_user_sessions(
    conn: Conn, user_id: uuid.UUID, keep_token_hash: bytes | None = None
) -> None:
    # IS DISTINCT FROM: with keep_token_hash NULL, every session matches.
    await conn.execute(
        "UPDATE sessions SET revoked_at = now()"
        " WHERE user_id = %s AND revoked_at IS NULL"
        " AND token_hash IS DISTINCT FROM %s",
        [user_id, keep_token_hash],
    )


async def insert_login_failure(
    conn: Conn,
    username_digest: bytes | None,
    ip: IPv4Address | IPv6Address | None,
) -> None:
    await conn.execute(
        "INSERT INTO login_failures (id, username_digest, ip, created_at, updated_at)"
        " VALUES (%s, %s, %s, now(), now())",
        [uuid.uuid7(), username_digest, ip],
    )


async def recent_failures_for_username(
    conn: Conn, username_digest: bytes, window: timedelta
) -> tuple[int, timedelta | None]:
    """(failures within `window`, time since the latest one)."""
    cursor = await conn.execute(
        "SELECT count(*), now() - max(created_at) FROM login_failures"
        " WHERE username_digest = %s AND created_at > now() - %s",
        [username_digest, window],
    )
    row = await cursor.fetchone()
    return (0, None) if row is None else (row[0], row[1])


async def recent_failures_for_ip(
    conn: Conn, ip: IPv4Address | IPv6Address, window: timedelta
) -> tuple[int, timedelta | None]:
    """(failures within `window`, time since the latest one)."""
    cursor = await conn.execute(
        "SELECT count(*), now() - max(created_at) FROM login_failures"
        " WHERE ip = %s AND created_at > now() - %s",
        [ip, window],
    )
    row = await cursor.fetchone()
    return (0, None) if row is None else (row[0], row[1])


async def delete_login_failures(conn: Conn, username_digest: bytes) -> None:
    await conn.execute(
        "DELETE FROM login_failures WHERE username_digest = %s", [username_digest]
    )


async def purge_login_failures(conn: Conn, older_than: timedelta) -> None:
    await conn.execute(
        "DELETE FROM login_failures WHERE created_at <= now() - %s", [older_than]
    )


async def session_started_at(conn: Conn, token_hash: bytes) -> datetime | None:
    cursor = await conn.execute(
        "SELECT created_at FROM sessions WHERE token_hash = %s", [token_hash]
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]
