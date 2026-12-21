"""SQL for TOTP, recovery codes, challenges and passkeys; no rules."""

import uuid
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    Passkey,
    PasskeyCredential,
    TotpCredential,
)

type Conn = AsyncConnection[TupleRow]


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
