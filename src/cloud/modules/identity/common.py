"""Helpers every part of identity uses: audit, conflicts, names, and the
platform permission check.
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.identity import errors
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import (
    Status,
    User,
)
from cloud.modules.identity.permissions import (
    PlatformPermission,
    platform_allows,
)

type Conn = AsyncConnection[TupleRow]


MAX_NAME_LENGTH = 100


MAX_TOKEN_LENGTH = 100
# Time to type the code from the app; after that, start again with the
# password.
CHALLENGE_LIFETIME = timedelta(minutes=5)

# Unique constraint name -> the field to name in the ConflictError message.
UNIQUE_FIELDS = {
    "users_username_key": "username",
    "users_email_key": "email",
    "organizations_slug_key": "slug",
    "organization_memberships_organization_id_user_id_key": "member",
    "passkeys_credential_id_key": "passkey",
}


async def authorize_platform(
    conn: Conn, actor_id: uuid.UUID, permission: PlatformPermission
) -> User:
    """The actor, who must be active and hold `permission` on the platform.

    Read from the database on every call, never from what the caller says:
    a role taken away counts immediately.
    """
    actor = await accounts_repo.get_user(conn, actor_id)
    if (
        actor is None
        or actor.status is not Status.ACTIVE
        or not platform_allows(
            is_platform_admin=actor.is_platform_admin, permission=permission
        )
    ):
        raise errors.NotAllowedError("not allowed")
    return actor


def check_name(label: str, value: str) -> str:
    # isprintable() rejects newlines and control characters, which have no
    # place in a name and could disturb logs or pages that show it.
    if not 1 <= len(value) <= MAX_NAME_LENGTH or not value.isprintable():
        raise errors.InvalidInputError(
            f"{label} must be 1-{MAX_NAME_LENGTH} printable characters"
        )
    return value


@asynccontextmanager
async def conflicts_as_errors(conn: Conn) -> AsyncIterator[None]:
    """Runs the block in a savepoint and turns unique violations into ConflictError.

    The savepoint matters: a failed INSERT would otherwise abort the caller's
    whole transaction.
    """
    try:
        async with conn.transaction():
            yield
    except UniqueViolation as error:
        field = UNIQUE_FIELDS.get(error.diag.constraint_name or "", "value")
        raise errors.ConflictError(f"{field} already exists") from None


async def audit(
    conn: Conn,
    action: str,
    actor_id: uuid.UUID | None,
    target_type: str,
    target_id: uuid.UUID,
    details: dict[str, str] | None = None,
    *,
    ip: IPv4Address | IPv6Address | None = None,
) -> None:
    event = AuditEvent(
        action=action,
        outcome=Outcome.SUCCESS,
        actor_id=actor_id,
        target_type=target_type,
        target_id=str(target_id),
        ip=ip,
        details=details or {},
    )
    await record(conn, event)
