"""Identity SQL only: no rules, no authorization (that is service.py)."""

import uuid
from datetime import datetime, timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    AccessToken,
    AppAccess,
    AuthorizationCode,
    ClientType,
    Group,
    Member,
    Membership,
    NewAccessToken,
    NewAuthorizationCode,
    NewRefreshToken,
    OAuthClient,
    Organization,
    Passkey,
    PasskeyCredential,
    RefreshToken,
    RefreshTokenUse,
    Role,
    Status,
    TotpCredential,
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
    return None if row is None else _user_from_row(row)


async def list_users(conn: Conn) -> list[User]:
    cursor = await conn.execute(
        "SELECT id, username, display_name, email, status, is_platform_admin"
        " FROM users ORDER BY username"
    )
    return [_user_from_row(row) for row in await cursor.fetchall()]


def _user_from_row(row: TupleRow) -> User:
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


# --- groups ------------------------------------------------------------------------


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
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    await conn.execute(
        "INSERT INTO group_memberships"
        " (id, organization_id, group_id, user_id, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, now(), now())",
        [uuid.uuid7(), organization_id, group_id, user_id],
    )


async def delete_group_membership(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    cursor = await conn.execute(
        "DELETE FROM group_memberships"
        " WHERE organization_id = %s AND group_id = %s AND user_id = %s",
        [organization_id, group_id, user_id],
    )
    return cursor.rowcount > 0


async def in_group(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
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
    conn: Conn, username_digest: bytes | None, ip: IPv4Address | IPv6Address | None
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


async def get_totp(conn: Conn, user_id: uuid.UUID) -> TotpCredential | None:
    cursor = await conn.execute(
        "SELECT secret_ciphertext, confirmed_at IS NOT NULL, last_used_step"
        " FROM totp_credentials WHERE user_id = %s",
        [user_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return TotpCredential(
        secret_ciphertext=row[0], confirmed=row[1], last_used_step=row[2]
    )


async def set_pending_totp(conn: Conn, user_id: uuid.UUID, ciphertext: bytes) -> bool:
    """Store an unconfirmed secret; False if a confirmed one exists.

    The WHERE clause is a second guard next to the service's check: an
    active secret is never overwritten here.
    """
    cursor = await conn.execute(
        "INSERT INTO totp_credentials (id, user_id, secret_ciphertext,"
        " created_at, updated_at) VALUES (%s, %s, %s, now(), now())"
        " ON CONFLICT (user_id) DO UPDATE"
        " SET secret_ciphertext = EXCLUDED.secret_ciphertext"
        " WHERE totp_credentials.confirmed_at IS NULL RETURNING id",
        [uuid.uuid7(), user_id, ciphertext],
    )
    return await cursor.fetchone() is not None


async def confirm_totp(conn: Conn, user_id: uuid.UUID, step: int) -> bool:
    cursor = await conn.execute(
        "UPDATE totp_credentials SET confirmed_at = now(), last_used_step = %s"
        " WHERE user_id = %s AND confirmed_at IS NULL RETURNING id",
        [step, user_id],
    )
    return await cursor.fetchone() is not None


async def use_totp_step(conn: Conn, user_id: uuid.UUID, step: int) -> bool:
    """Record `step` as used; False if it (or a later one) was used already.

    One statement, so two requests with the same code cannot both pass.
    """
    cursor = await conn.execute(
        "UPDATE totp_credentials SET last_used_step = %s"
        " WHERE user_id = %s AND confirmed_at IS NOT NULL"
        " AND (last_used_step IS NULL OR last_used_step < %s) RETURNING id",
        [step, user_id, step],
    )
    return await cursor.fetchone() is not None


async def insert_challenge(
    conn: Conn, user_id: uuid.UUID, token_hash: bytes, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO login_challenges (id, user_id, token_hash, expires_at,"
        " created_at, updated_at) VALUES (%s, %s, %s, now() + %s, now(), now())",
        [uuid.uuid7(), user_id, token_hash, lifetime],
    )


async def find_challenge(conn: Conn, token_hash: bytes) -> uuid.UUID | None:
    """The user of an unused, unexpired challenge."""
    cursor = await conn.execute(
        "SELECT user_id FROM login_challenges WHERE token_hash = %s"
        " AND used_at IS NULL AND expires_at > now()",
        [token_hash],
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]


async def use_challenge(conn: Conn, token_hash: bytes) -> bool:
    cursor = await conn.execute(
        "UPDATE login_challenges SET used_at = now() WHERE token_hash = %s"
        " AND used_at IS NULL AND expires_at > now() RETURNING id",
        [token_hash],
    )
    return await cursor.fetchone() is not None


async def purge_challenges(conn: Conn) -> None:
    await conn.execute("DELETE FROM login_challenges WHERE expires_at <= now()")


async def replace_recovery_codes(
    conn: Conn, user_id: uuid.UUID, code_hashes: list[bytes]
) -> None:
    await conn.execute("DELETE FROM recovery_codes WHERE user_id = %s", [user_id])
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO recovery_codes (id, user_id, code_hash, created_at,"
            " updated_at) VALUES (%s, %s, %s, now(), now())",
            [(uuid.uuid7(), user_id, code_hash) for code_hash in code_hashes],
        )


async def use_recovery_code(conn: Conn, user_id: uuid.UUID, code_hash: bytes) -> bool:
    """Mark an unused code as used; False if there is none. One statement,
    so two requests with the same code cannot both pass."""
    cursor = await conn.execute(
        "UPDATE recovery_codes SET used_at = now() WHERE user_id = %s"
        " AND code_hash = %s AND used_at IS NULL RETURNING id",
        [user_id, code_hash],
    )
    return await cursor.fetchone() is not None


async def count_unused_recovery_codes(conn: Conn, user_id: uuid.UUID) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM recovery_codes WHERE user_id = %s AND used_at IS NULL",
        [user_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def delete_mfa(conn: Conn, user_id: uuid.UUID) -> None:
    """Remove every second factor of a user, and pending login challenges."""
    for statement in (
        "DELETE FROM totp_credentials WHERE user_id = %s",
        "DELETE FROM recovery_codes WHERE user_id = %s",
        "DELETE FROM login_challenges WHERE user_id = %s",
        "DELETE FROM passkeys WHERE user_id = %s",
        "DELETE FROM passkey_registration_challenges WHERE user_id = %s",
    ):
        await conn.execute(statement, [user_id])


async def list_passkeys(conn: Conn, user_id: uuid.UUID) -> list[Passkey]:
    cursor = await conn.execute(
        "SELECT id, name, created_at, last_used_at FROM passkeys"
        " WHERE user_id = %s ORDER BY created_at",
        [user_id],
    )
    return [
        Passkey(id=row[0], name=row[1], created_at=row[2], last_used_at=row[3])
        for row in await cursor.fetchall()
    ]


async def list_passkey_credential_ids(conn: Conn, user_id: uuid.UUID) -> list[bytes]:
    cursor = await conn.execute(
        "SELECT credential_id FROM passkeys WHERE user_id = %s ORDER BY created_at",
        [user_id],
    )
    return [row[0] for row in await cursor.fetchall()]


async def insert_passkey(
    conn: Conn,
    user_id: uuid.UUID,
    name: str,
    credential_id: bytes,
    public_key: bytes,
    sign_count: int,
) -> None:
    await conn.execute(
        "INSERT INTO passkeys (id, user_id, credential_id, public_key, sign_count,"
        " name, created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, now(), now())",
        [uuid.uuid7(), user_id, credential_id, public_key, sign_count, name],
    )


async def set_registration_challenge(
    conn: Conn, user_id: uuid.UUID, challenge: bytes, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO passkey_registration_challenges (id, user_id, challenge,"
        " expires_at, created_at, updated_at)"
        " VALUES (%s, %s, %s, now() + %s, now(), now())"
        " ON CONFLICT (user_id) DO UPDATE SET challenge = EXCLUDED.challenge,"
        " expires_at = EXCLUDED.expires_at",
        [uuid.uuid7(), user_id, challenge, lifetime],
    )


async def take_registration_challenge(conn: Conn, user_id: uuid.UUID) -> bytes | None:
    """Remove the user's challenge; return it only if it has not expired."""
    cursor = await conn.execute(
        "DELETE FROM passkey_registration_challenges WHERE user_id = %s"
        " RETURNING challenge, expires_at > now()",
        [user_id],
    )
    row = await cursor.fetchone()
    return row[0] if row is not None and row[1] else None


async def insert_passkey_login_challenge(
    conn: Conn, token_hash: bytes, challenge: bytes, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO passkey_login_challenges (id, token_hash, challenge,"
        " expires_at, created_at, updated_at)"
        " VALUES (%s, %s, %s, now() + %s, now(), now())",
        [uuid.uuid7(), token_hash, challenge, lifetime],
    )


async def take_passkey_login_challenge(conn: Conn, token_hash: bytes) -> bytes | None:
    """Remove the challenge; return it only if it has not expired."""
    cursor = await conn.execute(
        "DELETE FROM passkey_login_challenges WHERE token_hash = %s"
        " RETURNING challenge, expires_at > now()",
        [token_hash],
    )
    row = await cursor.fetchone()
    return row[0] if row is not None and row[1] else None


async def purge_passkey_login_challenges(conn: Conn) -> None:
    await conn.execute("DELETE FROM passkey_login_challenges WHERE expires_at <= now()")


async def find_passkey(conn: Conn, credential_id: bytes) -> PasskeyCredential | None:
    cursor = await conn.execute(
        "SELECT id, user_id, public_key, sign_count FROM passkeys"
        " WHERE credential_id = %s",
        [credential_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return PasskeyCredential(
        id=row[0], user_id=row[1], public_key=row[2], sign_count=row[3]
    )


async def record_passkey_use(
    conn: Conn, passkey_id: uuid.UUID, sign_count: int
) -> None:
    await conn.execute(
        "UPDATE passkeys SET sign_count = %s, last_used_at = now() WHERE id = %s",
        [sign_count, passkey_id],
    )


async def has_passkey(conn: Conn, user_id: uuid.UUID) -> bool:
    cursor = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM passkeys WHERE user_id = %s)", [user_id]
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def passkey_belongs_to(
    conn: Conn, user_id: uuid.UUID, passkey_id: uuid.UUID
) -> bool:
    cursor = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM passkeys WHERE id = %s AND user_id = %s)",
        [passkey_id, user_id],
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def delete_passkey(conn: Conn, user_id: uuid.UUID, passkey_id: uuid.UUID) -> None:
    # user_id in the WHERE clause too: defense in depth next to the check.
    await conn.execute(
        "DELETE FROM passkeys WHERE id = %s AND user_id = %s", [passkey_id, user_id]
    )


# --- OAuth clients and authorization codes ------------------------------------


async def insert_oauth_client(
    conn: Conn, client: OAuthClient, secret_hash: str | None = None
) -> None:
    await conn.execute(
        "INSERT INTO oauth_clients (id, client_id, name, client_type, secret_hash,"
        " redirect_uris, scopes, first_party, organization_id, minimum_role,"
        " required_group_id, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())",
        [
            client.id,
            client.client_id,
            client.name,
            client.client_type.value,
            secret_hash,
            list(client.redirect_uris),
            sorted(client.scopes),
            client.first_party,
            client.organization_id,
            _role_value(client.minimum_role),
            client.required_group_id,
        ],
    )


async def get_oauth_client(conn: Conn, client_id: str) -> OAuthClient | None:
    cursor = await conn.execute(
        "SELECT id, client_id, name, client_type, redirect_uris, scopes, first_party,"
        " organization_id, minimum_role, required_group_id"
        " FROM oauth_clients WHERE client_id = %s",
        [client_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _oauth_client(row)


async def get_oauth_client_by_id(conn: Conn, id: uuid.UUID) -> OAuthClient | None:
    cursor = await conn.execute(
        "SELECT id, client_id, name, client_type, redirect_uris, scopes, first_party,"
        " organization_id, minimum_role, required_group_id"
        " FROM oauth_clients WHERE id = %s",
        [id],
    )
    row = await cursor.fetchone()
    return None if row is None else _oauth_client(row)


async def list_oauth_clients(conn: Conn) -> list[OAuthClient]:
    cursor = await conn.execute(
        "SELECT id, client_id, name, client_type, redirect_uris, scopes, first_party,"
        " organization_id, minimum_role, required_group_id"
        " FROM oauth_clients ORDER BY lower(name), id"
    )
    return [_oauth_client(row) for row in await cursor.fetchall()]


async def update_oauth_client(conn: Conn, client: OAuthClient) -> None:
    # client_id and client_type stay: apps are configured with the id.
    await conn.execute(
        "UPDATE oauth_clients SET name = %s, redirect_uris = %s, scopes = %s,"
        " first_party = %s, organization_id = %s, minimum_role = %s,"
        " required_group_id = %s WHERE id = %s",
        [
            client.name,
            list(client.redirect_uris),
            sorted(client.scopes),
            client.first_party,
            client.organization_id,
            _role_value(client.minimum_role),
            client.required_group_id,
            client.id,
        ],
    )


async def get_oauth_client_secret_hash(conn: Conn, id: uuid.UUID) -> str | None:
    cursor = await conn.execute(
        "SELECT secret_hash FROM oauth_clients WHERE id = %s", [id]
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]


async def set_oauth_client_secret_hash(
    conn: Conn, id: uuid.UUID, secret_hash: str
) -> None:
    # Only for confidential clients: the table's CHECK refuses it otherwise.
    await conn.execute(
        "UPDATE oauth_clients SET secret_hash = %s WHERE id = %s", [secret_hash, id]
    )


async def delete_oauth_client(conn: Conn, id: uuid.UUID) -> None:
    # Codes, tokens and refresh families go with it (ON DELETE CASCADE).
    await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [id])


def _oauth_client(row: TupleRow) -> OAuthClient:
    return OAuthClient(
        id=row[0],
        client_id=row[1],
        name=row[2],
        client_type=ClientType(row[3]),
        redirect_uris=tuple(row[4]),
        scopes=frozenset(row[5]),
        first_party=row[6],
        organization_id=row[7],
        minimum_role=None if row[8] is None else Role(row[8]),
        required_group_id=row[9],
    )


def _role_value(role: Role | None) -> str | None:
    return None if role is None else role.value


async def insert_authorization_code(
    conn: Conn, code: NewAuthorizationCode, code_hash: bytes, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO authorization_codes (id, code_hash, client_id, user_id,"
        " redirect_uri, scope, nonce, code_challenge, auth_time, expires_at,"
        " created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now() + %s, now(), now())",
        [
            uuid.uuid7(),
            code_hash,
            code.client_id,
            code.user_id,
            code.redirect_uri,
            code.scope,
            code.nonce,
            code.code_challenge,
            code.auth_time,
            lifetime,
        ],
    )


async def nonce_in_use(conn: Conn, client_id: uuid.UUID, nonce: str) -> bool:
    """Whether a live code of this client already carries this nonce."""
    cursor = await conn.execute(
        "SELECT 1 FROM authorization_codes"
        " WHERE client_id = %s AND nonce = %s AND expires_at > now()",
        [client_id, nonce],
    )
    return await cursor.fetchone() is not None


async def purge_authorization_codes(conn: Conn) -> None:
    await conn.execute("DELETE FROM authorization_codes WHERE expires_at <= now()")


async def take_authorization_code(
    conn: Conn, code_hash: bytes
) -> AuthorizationCode | None:
    """Remove a live code and return it: in one statement, so it works once."""
    cursor = await conn.execute(
        "DELETE FROM authorization_codes"
        " WHERE code_hash = %s AND expires_at > now()"
        " RETURNING client_id, user_id, redirect_uri, scope, nonce,"
        " code_challenge, auth_time",
        [code_hash],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return AuthorizationCode(
        client_id=row[0],
        user_id=row[1],
        redirect_uri=row[2],
        scope=row[3],
        nonce=row[4],
        code_challenge=row[5],
        auth_time=row[6],
    )


async def insert_access_token(
    conn: Conn, token: NewAccessToken, token_hash: bytes, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO access_tokens (id, token_hash, client_id, user_id, scope,"
        " family_id, expires_at, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, now() + %s, now(), now())",
        [
            uuid.uuid7(),
            token_hash,
            token.client_id,
            token.user_id,
            token.scope,
            token.family_id,
            lifetime,
        ],
    )


async def get_access_token(conn: Conn, token_hash: bytes) -> AccessToken | None:
    cursor = await conn.execute(
        "SELECT client_id, user_id, scope FROM access_tokens"
        " WHERE token_hash = %s AND expires_at > now()",
        [token_hash],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return AccessToken(client_id=row[0], user_id=row[1], scope=row[2])


async def purge_access_tokens(conn: Conn) -> None:
    await conn.execute("DELETE FROM access_tokens WHERE expires_at <= now()")


async def insert_refresh_family(
    conn: Conn, token: NewRefreshToken, lifetime: timedelta
) -> None:
    await conn.execute(
        "INSERT INTO refresh_token_families (id, client_id, user_id, scope,"
        " auth_time, expires_at, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, now() + %s, now(), now())",
        [
            token.family_id,
            token.client_id,
            token.user_id,
            token.scope,
            token.auth_time,
            lifetime,
        ],
    )


async def insert_refresh_token(
    conn: Conn, family_id: uuid.UUID, token_hash: bytes, idle_lifetime: timedelta
) -> None:
    """A new token of the family; it never outlives the family itself."""
    await conn.execute(
        "INSERT INTO refresh_tokens (id, token_hash, family_id, expires_at,"
        " created_at, updated_at)"
        " SELECT %s, %s, id, least(now() + %s, expires_at), now(), now()"
        " FROM refresh_token_families WHERE id = %s",
        [uuid.uuid7(), token_hash, idle_lifetime, family_id],
    )


async def find_refresh_token(conn: Conn, token_hash: bytes) -> RefreshTokenUse | None:
    """The token and its family, locked until commit.

    The lock makes two uses at the same moment take turns: the second one
    sees the first's mark and counts as a reuse.
    """
    cursor = await conn.execute(
        "SELECT t.used_at IS NOT NULL,"
        " t.expires_at > now() AND f.expires_at > now() AND f.revoked_at IS NULL,"
        " f.id, f.client_id, f.user_id, f.scope, f.auth_time"
        " FROM refresh_tokens t JOIN refresh_token_families f ON f.id = t.family_id"
        " WHERE t.token_hash = %s FOR UPDATE OF t",
        [token_hash],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return RefreshTokenUse(
        token=RefreshToken(
            family_id=row[2],
            client_id=row[3],
            user_id=row[4],
            scope=row[5],
            auth_time=row[6],
        ),
        reused=row[0],
        live=row[1],
    )


async def mark_refresh_token_used(conn: Conn, token_hash: bytes) -> None:
    await conn.execute(
        "UPDATE refresh_tokens SET used_at = now() WHERE token_hash = %s",
        [token_hash],
    )


async def revoke_refresh_family(conn: Conn, family_id: uuid.UUID) -> None:
    """End the family and every access token that came from it."""
    await conn.execute(
        "UPDATE refresh_token_families SET revoked_at = now()"
        " WHERE id = %s AND revoked_at IS NULL",
        [family_id],
    )
    await conn.execute("DELETE FROM access_tokens WHERE family_id = %s", [family_id])


async def delete_access_token(conn: Conn, token_hash: bytes) -> None:
    await conn.execute("DELETE FROM access_tokens WHERE token_hash = %s", [token_hash])


async def revoke_user_oauth_grants(conn: Conn, user_id: uuid.UUID) -> None:
    """End every app's access for this user: all families, all access tokens."""
    await conn.execute(
        "UPDATE refresh_token_families SET revoked_at = now()"
        " WHERE user_id = %s AND revoked_at IS NULL",
        [user_id],
    )
    await conn.execute("DELETE FROM access_tokens WHERE user_id = %s", [user_id])


async def revoke_client_oauth_grants(conn: Conn, client_id: uuid.UUID) -> None:
    """End this client's access for every user: families and access tokens."""
    await conn.execute(
        "UPDATE refresh_token_families SET revoked_at = now()"
        " WHERE client_id = %s AND revoked_at IS NULL",
        [client_id],
    )
    await conn.execute("DELETE FROM access_tokens WHERE client_id = %s", [client_id])


async def delete_client_authorization_codes(conn: Conn, client_id: uuid.UUID) -> None:
    await conn.execute(
        "DELETE FROM authorization_codes WHERE client_id = %s", [client_id]
    )


async def list_app_access(conn: Conn, user_id: uuid.UUID) -> list[AppAccess]:
    """Per app, the user's families that can still be used."""
    cursor = await conn.execute(
        "SELECT c.id, c.name, string_agg(f.scope, ' '), count(DISTINCT f.id),"
        " min(f.created_at), max(t.created_at)"
        " FROM refresh_token_families f"
        " JOIN oauth_clients c ON c.id = f.client_id"
        " JOIN refresh_tokens t ON t.family_id = f.id"
        " WHERE f.user_id = %s AND f.revoked_at IS NULL AND f.expires_at > now()"
        " AND t.used_at IS NULL AND t.expires_at > now()"
        " GROUP BY c.id, c.name ORDER BY lower(c.name), c.id",
        [user_id],
    )
    return [
        AppAccess(
            client_id=row[0],
            client_name=row[1],
            scope=frozenset(row[2].split()),
            devices=row[3],
            since=row[4],
            last_used=row[5],
            consent_until=None,
        )
        for row in await cursor.fetchall()
    ]


async def revoke_user_client_grants(
    conn: Conn, user_id: uuid.UUID, client_id: uuid.UUID
) -> int:
    """End one app's access for one user; how many families were live."""
    cursor = await conn.execute(
        "UPDATE refresh_token_families SET revoked_at = now()"
        " WHERE user_id = %s AND client_id = %s AND revoked_at IS NULL"
        " AND expires_at > now()",
        [user_id, client_id],
    )
    await conn.execute(
        "DELETE FROM access_tokens WHERE user_id = %s AND client_id = %s",
        [user_id, client_id],
    )
    return cursor.rowcount


async def get_consent_scope(
    conn: Conn, user_id: uuid.UUID, client_id: uuid.UUID
) -> frozenset[str] | None:
    """What this user allowed this app, if that has not expired."""
    cursor = await conn.execute(
        "SELECT scope FROM oauth_consents"
        " WHERE user_id = %s AND client_id = %s AND expires_at > now()",
        [user_id, client_id],
    )
    row = await cursor.fetchone()
    return None if row is None else frozenset(row[0].split())


async def save_consent(
    conn: Conn,
    user_id: uuid.UUID,
    client_id: uuid.UUID,
    scope: str,
    lifetime: timedelta,
) -> None:
    # Replaced, never merged: only what the page just showed is remembered.
    await conn.execute(
        "INSERT INTO oauth_consents (id, user_id, client_id, scope, expires_at,"
        " created_at, updated_at) VALUES (%s, %s, %s, %s, now() + %s, now(), now())"
        " ON CONFLICT (user_id, client_id)"
        " DO UPDATE SET scope = excluded.scope, expires_at = excluded.expires_at",
        [uuid.uuid7(), user_id, client_id, scope, lifetime],
    )


async def delete_consent(conn: Conn, user_id: uuid.UUID, client_id: uuid.UUID) -> bool:
    """Forget one consent; whether a live one was there."""
    cursor = await conn.execute(
        "DELETE FROM oauth_consents WHERE user_id = %s AND client_id = %s"
        " RETURNING expires_at > now()",
        [user_id, client_id],
    )
    row = await cursor.fetchone()
    return row is not None and bool(row[0])


async def delete_client_consents(conn: Conn, client_id: uuid.UUID) -> None:
    await conn.execute("DELETE FROM oauth_consents WHERE client_id = %s", [client_id])


async def list_consents(conn: Conn, user_id: uuid.UUID) -> list[AppAccess]:
    """Per app, the user's live consent, in the shape of the access list."""
    cursor = await conn.execute(
        "SELECT c.id, c.name, o.scope, o.created_at, o.expires_at"
        " FROM oauth_consents o JOIN oauth_clients c ON c.id = o.client_id"
        " WHERE o.user_id = %s AND o.expires_at > now()",
        [user_id],
    )
    return [
        AppAccess(
            client_id=row[0],
            client_name=row[1],
            scope=frozenset(row[2].split()),
            devices=0,
            since=row[3],
            last_used=None,
            consent_until=row[4],
        )
        for row in await cursor.fetchall()
    ]


async def purge_consents(conn: Conn) -> None:
    await conn.execute("DELETE FROM oauth_consents WHERE expires_at <= now()")


async def purge_refresh_families(conn: Conn) -> None:
    # Revoked families stay until they expire: a reuse must still be seen.
    await conn.execute("DELETE FROM refresh_token_families WHERE expires_at <= now()")


async def session_started_at(conn: Conn, token_hash: bytes) -> datetime | None:
    cursor = await conn.execute(
        "SELECT created_at FROM sessions WHERE token_hash = %s", [token_hash]
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]
