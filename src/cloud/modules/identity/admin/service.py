"""Managing accounts (platform admins).

The sensitive actions ask the admin's own password again, so a stolen
admin session alone cannot lock family members out or take their
accounts over. A wrong password returns False rather than raising, so
the failure is committed and counts for throttling, like every other
password check.
"""

import uuid
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import credentials
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.models import (
    Status,
    User,
)
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.permissions import (
    PlatformPermission,
)

type Conn = AsyncConnection[TupleRow]


async def list_users(conn: Conn, actor_id: uuid.UUID) -> list[User]:
    await common.authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    return await accounts_repo.list_users(conn)


async def user_for_admin(conn: Conn, actor_id: uuid.UUID, user_id: uuid.UUID) -> User:
    await common.authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.UnknownUserError
    return user


async def set_user_status(
    conn: Conn,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    status: Status,
    admin_password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Disable or enable an account; disabling ends all of its sessions."""
    if not await _confirm_admin(conn, actor_id, user_id, admin_password, ip):
        return False
    await accounts_repo.set_user_status(conn, user_id, status)
    if status is Status.DISABLED:
        await accounts_repo.revoke_user_sessions(conn, user_id)
        # Apps too: enabling the account again must not bring old tokens back.
        await oidc_repo.revoke_user_oauth_grants(conn, user_id)
    action = (
        "identity.user_disabled"
        if status is Status.DISABLED
        else "identity.user_enabled"
    )
    await common.audit(conn, action, actor_id, "user", user_id, ip=ip)
    return True


async def admin_set_password(
    conn: Conn,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    password: str,
    admin_password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    if not await _confirm_admin(conn, actor_id, user_id, admin_password, ip):
        return False
    await accounts_service.set_password(conn, actor_id, user_id, password)
    return True


async def admin_reset_mfa(
    conn: Conn,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    admin_password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    if not await _confirm_admin(conn, actor_id, user_id, admin_password, ip):
        return False
    await mfa_service.reset_mfa(conn, actor_id, user_id)
    return True


async def record_denied(
    conn: Conn,
    actor_id: uuid.UUID,
    attempted: str,
    target_id: uuid.UUID | None,
    *,
    ip: IPv4Address | IPv6Address | None,
    target_type: str = "user",
) -> None:
    """Audit an admin action the actor's rights did not allow.

    Use a connection of its own: the refused action itself is rolled back,
    and an event recorded with it would be rolled back too.
    """
    await record(
        conn,
        AuditEvent(
            action="identity.admin_denied",
            outcome=Outcome.DENIED,
            actor_id=actor_id,
            target_type=None if target_id is None else target_type,
            target_id=None if target_id is None else str(target_id),
            ip=ip,
            details={"attempted": attempted},
        ),
    )


async def _confirm_admin(
    conn: Conn,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Whether the actor may manage `user_id` and just typed their password.

    Never on oneself: disabling or resetting one's own account could lock
    the platform out, and a stolen session could strip the admin's factor.
    """
    actor = await common.authorize_platform(
        conn, actor_id, PlatformPermission.USERS_MANAGE
    )
    if actor.id == user_id:
        raise errors.NotAllowedError("not allowed")
    if await accounts_repo.get_user(conn, user_id) is None:
        raise errors.UnknownUserError
    return await credentials.reauthenticated(conn, actor, admin_password, ip)


async def confirm_platform_admin(
    conn: Conn,
    actor_id: uuid.UUID,
    permission: PlatformPermission,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Whether the actor holds `permission` and just typed their password.

    Checks the permission itself as well, so no caller can skip it.
    """
    actor = await common.authorize_platform(conn, actor_id, permission)
    return await credentials.reauthenticated(conn, actor, admin_password, ip)
