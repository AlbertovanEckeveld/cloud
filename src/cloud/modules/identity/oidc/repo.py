"""SQL for OAuth clients, codes, tokens and consents; no rules."""

import uuid
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    AccessToken,
    AppAccess,
    AuthorizationCode,
    ClientType,
    NewAccessToken,
    NewAuthorizationCode,
    NewRefreshToken,
    OAuthClient,
    RefreshToken,
    RefreshTokenUse,
    Role,
)

type Conn = AsyncConnection[TupleRow]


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
