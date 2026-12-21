"""Checking a password, with login throttling.

Within the window, a few failures are free; after that each further
attempt must wait twice as long as the one before. A delay instead of
a hard lockout: an attacker can slow an account down, but never lock
its owner out for long.
"""

import hashlib
import math
import uuid
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import passwords, repo
from cloud.modules.identity.models import (
    User,
)

type Conn = AsyncConnection[TupleRow]


# Login throttling. Within the window, this many failures are free; after
# that each further attempt must wait twice as long as the one before
# (1 s, 2 s, 4 s ...) up to the cap. A delay instead of a hard lockout: an
# attacker can slow an account down, but never lock its owner out for long.
THROTTLE_WINDOW = timedelta(minutes=15)


FREE_FAILURES_PER_USERNAME = 5


# Higher: a household shares one address, and this catches password
# spraying (a few tries on many accounts) rather than one person mistyping.
FREE_FAILURES_PER_IP = 20


MAX_THROTTLE_DELAY = timedelta(minutes=15)


async def reauthenticated(
    conn: Conn,
    actor: User,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    digest = username_digest(actor.username)
    await check_throttle(conn, digest, ip)
    if not await password_matches(conn, actor.id, admin_password):
        await record_failure(conn, digest, ip)
        return False
    return True


async def password_matches(conn: Conn, user_id: uuid.UUID, password: str) -> bool:
    stored = await repo.get_password_hash(conn, user_id)
    return stored is not None and await passwords.verify_password(stored, password)


async def record_failure(
    conn: Conn, digest: bytes | None, ip: IPv4Address | IPv6Address | None
) -> None:
    await repo.purge_login_failures(conn, THROTTLE_WINDOW)
    await repo.insert_login_failure(conn, digest, ip)


async def check_throttle(
    conn: Conn, digest: bytes | None, ip: IPv4Address | IPv6Address | None
) -> None:
    # Known and unknown usernames are counted alike, so the throttle reveals
    # nothing about which accounts exist. Concurrent attempts may each see
    # the count before the others add to it; the connection pool (a handful
    # of connections) bounds that overshoot.
    # No digest: a passkey login, where nobody typed a username.
    wait = timedelta(0)
    if digest is not None:
        wait = _remaining_wait(
            await repo.recent_failures_for_username(conn, digest, THROTTLE_WINDOW),
            FREE_FAILURES_PER_USERNAME,
        )
    if ip is not None:
        by_ip = await repo.recent_failures_for_ip(conn, ip, THROTTLE_WINDOW)
        wait = max(wait, _remaining_wait(by_ip, FREE_FAILURES_PER_IP))
    if wait > timedelta(0):
        raise errors.TooManyAttemptsError(math.ceil(wait.total_seconds()))


def _remaining_wait(found: tuple[int, timedelta | None], free: int) -> timedelta:
    failures, since_last = found
    if failures < free or since_last is None:
        return timedelta(0)
    # Cap the exponent too: 2**failures would grow without bound.
    delay = min(timedelta(seconds=2 ** min(failures - free, 20)), MAX_THROTTLE_DELAY)
    return max(delay - since_last, timedelta(0))


def username_digest(username: str) -> bytes:
    # A digest, never the typed text: that may be a password typed into the
    # wrong field. Lowercased like the lookup, so case gives no extra tries.
    return hashlib.sha256(username.lower().encode()).digest()


def hash_token(token: str) -> bytes:
    # A plain SHA-256 is enough: the token is 256 random bits, so unlike a
    # password there is nothing to guess and no need for a slow hash.
    return hashlib.sha256(token.encode()).digest()


async def audit_failed_login(
    conn: Conn, username: str, ip: IPv4Address | IPv6Address | None
) -> None:
    # Name the account only if it exists. The typed username itself is never
    # stored: people sometimes type their password into that field.
    known = await repo.get_user_by_username(
        conn, username.lower()[: common.MAX_TOKEN_LENGTH]
    )
    event = AuditEvent(
        action="identity.login_failed",
        outcome=Outcome.FAILURE,
        target_type=None if known is None else "user",
        target_id=None if known is None else str(known.id),
        ip=ip,
    )
    await record(conn, event)
