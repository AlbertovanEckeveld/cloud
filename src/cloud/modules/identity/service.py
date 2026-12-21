"""Identity rules: who may create users and organizations, and manage members.

Every action checks the actor's rights here, against the database (never a
role the caller passes in), and records an audit event in the same
transaction. Input is validated here too, so callers other than HTTP routes
(such as an admin command) get the same checks.
"""

import hashlib
import math
import re
import secrets
import time
import unicodedata
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.core.config import Secret
from cloud.modules.identity import passkeys, passwords, recovery, repo, totp
from cloud.modules.identity.models import (
    Group,
    GroupWithMembers,
    Member,
    Membership,
    Organization,
    Passkey,
    Role,
    Status,
    User,
)
from cloud.modules.identity.permissions import (
    OrganizationPermission,
    PlatformPermission,
    platform_allows,
    role_allows,
)

type Conn = AsyncConnection[TupleRow]

USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}", re.ASCII)
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,39}", re.ASCII)
# Deliberately loose: without a mail server the address cannot be verified
# anyway; this only rejects values that are clearly not an address.
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_EMAIL_LENGTH = 254
MAX_NAME_LENGTH = 100

SESSION_LIFETIME = timedelta(days=30)  # absolute: then log in again
SESSION_IDLE_TIMEOUT = timedelta(hours=24)
# last_seen_at is refreshed at most this often: not one write per request.
SESSION_TOUCH_INTERVAL = timedelta(minutes=5)
MAX_TOKEN_LENGTH = 100
MAX_USER_AGENT_LENGTH = 200
# Time to type the code from the app; after that, start again with the
# password.
CHALLENGE_LIFETIME = timedelta(minutes=5)
MAX_PASSKEY_NAME = 50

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

# Unique constraint name -> the field to name in the ConflictError message.
UNIQUE_FIELDS = {
    "users_username_key": "username",
    "users_email_key": "email",
    "organizations_slug_key": "slug",
    "organization_memberships_organization_id_user_id_key": "member",
    "passkeys_credential_id_key": "passkey",
}


class IdentityError(Exception):
    """Base class; messages are safe to show to the actor."""


class NotAllowedError(IdentityError):
    pass


class InvalidInputError(IdentityError):
    pass


class UnknownUserError(InvalidInputError):
    def __init__(self) -> None:
        super().__init__("user does not exist")


class UnknownOrganizationError(IdentityError):
    """Not found, or the actor is not a member: the same answer for both.

    `organization_id` is set when it does exist, so the caller can audit the
    attempt; it must never decide what the actor is shown.
    """

    def __init__(self, organization_id: uuid.UUID | None = None) -> None:
        super().__init__("organization does not exist")
        self.organization_id = organization_id


class LastOwnerError(NotAllowedError):
    """A rule rather than a missing right: say why, instead of refusing."""

    def __init__(self) -> None:
        super().__init__("the last owner cannot be removed or demoted")


class ConflictError(IdentityError):
    pass


class ChallengeExpiredError(IdentityError):
    """The step after the password is unknown, used or expired: start over."""

    def __init__(self) -> None:
        super().__init__("log in again")


class TooManyAttemptsError(IdentityError):
    """Login refused without checking the password; try again later."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many failed logins, try again later")
        self.retry_after = retry_after  # whole seconds, at least 1


# --- users and organizations (platform admins only) ------------------------


async def create_user(
    conn: Conn,
    actor_id: uuid.UUID,
    *,
    username: str,
    display_name: str,
    email: str | None = None,
    is_platform_admin: bool = False,
) -> User:
    await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = User(
        id=uuid.uuid7(),
        username=_normalize_username(username),
        display_name=_check_name("display name", display_name),
        email=None if email is None else _normalize_email(email),
        status=Status.ACTIVE,
        is_platform_admin=is_platform_admin,
    )
    async with _conflicts_as_errors(conn):
        await repo.insert_user(conn, user)
    await _audit(conn, "identity.user_created", actor_id, "user", user.id)
    return user


async def create_organization(
    conn: Conn, actor_id: uuid.UUID, *, slug: str, name: str, owner_id: uuid.UUID
) -> Organization:
    """Created with an owner, so an organization never exists without one."""
    await _authorize_platform(conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE)
    if not SLUG.fullmatch(slug):
        raise InvalidInputError(
            "slug must be 2-40 lowercase letters, digits or hyphens"
        )
    organization = Organization(
        id=uuid.uuid7(), slug=slug, name=_check_name("name", name)
    )
    if await repo.get_user(conn, owner_id) is None:
        raise InvalidInputError("owner does not exist")
    async with _conflicts_as_errors(conn):
        await repo.insert_organization(conn, organization)
        await repo.insert_membership(conn, organization.id, owner_id, Role.OWNER)
    await _audit(
        conn, "identity.organization_created", actor_id, "organization", organization.id
    )
    return organization


# --- managing accounts (platform admins) ------------------------------------
#
# The sensitive actions ask the admin's own password again, so a stolen
# admin session alone cannot lock family members out or take their accounts
# over. A wrong password returns False rather than raising, so the failure
# is committed and counts for throttling, like every other password check.


async def list_users(conn: Conn, actor_id: uuid.UUID) -> list[User]:
    await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    return await repo.list_users(conn)


async def user_for_admin(conn: Conn, actor_id: uuid.UUID, user_id: uuid.UUID) -> User:
    await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise UnknownUserError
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
    await repo.set_user_status(conn, user_id, status)
    if status is Status.DISABLED:
        await repo.revoke_user_sessions(conn, user_id)
        # Apps too: enabling the account again must not bring old tokens back.
        await repo.revoke_user_oauth_grants(conn, user_id)
    action = (
        "identity.user_disabled"
        if status is Status.DISABLED
        else "identity.user_enabled"
    )
    await _audit(conn, action, actor_id, "user", user_id, ip=ip)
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
    await set_password(conn, actor_id, user_id, password)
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
    await reset_mfa(conn, actor_id, user_id)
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
    actor = await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    if actor.id == user_id:
        raise NotAllowedError("not allowed")
    if await repo.get_user(conn, user_id) is None:
        raise UnknownUserError
    return await _reauthenticated(conn, actor, admin_password, ip)


async def authorize_platform(
    conn: Conn, actor_id: uuid.UUID, permission: PlatformPermission
) -> None:
    """For other parts of identity (the OIDC client pages): NotAllowedError."""
    await _authorize_platform(conn, actor_id, permission)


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
    actor = await _authorize_platform(conn, actor_id, permission)
    return await _reauthenticated(conn, actor, admin_password, ip)


async def _reauthenticated(
    conn: Conn,
    actor: User,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    digest = _username_digest(actor.username)
    await _check_throttle(conn, digest, ip)
    if not await _password_matches(conn, actor.id, admin_password):
        await _record_failure(conn, digest, ip)
        return False
    return True


async def create_organization_with_owner(
    conn: Conn,
    actor_id: uuid.UUID,
    *,
    slug: str,
    name: str,
    owner_username: str,
) -> Organization:
    """For the admin pages, where the owner is typed as a username."""
    # Authorized before the lookup: otherwise the answer would tell anyone
    # which usernames exist.
    await _authorize_platform(conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE)
    owner = await repo.get_user_by_username(
        conn, owner_username.lower()[:MAX_TOKEN_LENGTH]
    )
    if owner is None:
        raise UnknownUserError
    return await create_organization(
        conn, actor_id, slug=slug, name=name, owner_id=owner.id
    )


async def list_organizations(conn: Conn, actor_id: uuid.UUID) -> list[Organization]:
    # Whoever creates organizations must see which exist (and which slugs
    # are taken); nobody else sees organizations they are not in.
    await _authorize_platform(conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE)
    return await repo.list_organizations(conn)


async def my_organizations(conn: Conn, user_id: uuid.UUID) -> list[Membership]:
    return await repo.list_memberships(conn, user_id)


# --- passwords ----------------------------------------------------------------


async def bootstrap_admin(
    conn: Conn, *, username: str, display_name: str, password: str
) -> User:
    """Create the very first platform admin; refused once any admin exists.

    Run inside a transaction: the lock that makes concurrent bootstraps safe
    lasts until commit.
    """
    await repo.lock_bootstrap(conn)
    if await repo.platform_admin_exists(conn):
        raise NotAllowedError("a platform admin already exists")
    user = User(
        id=uuid.uuid7(),
        username=_normalize_username(username),
        display_name=_check_name("display name", display_name),
        email=None,
        status=Status.ACTIVE,
        is_platform_admin=True,
    )
    _check_password_policy(password, user)
    async with _conflicts_as_errors(conn):
        await repo.insert_user(conn, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(password))
    await _audit(conn, "identity.admin_bootstrapped", None, "user", user.id)
    return user


async def set_password(
    conn: Conn, actor_id: uuid.UUID, user_id: uuid.UUID, password: str
) -> None:
    """A platform admin sets (resets) someone's password."""
    await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise InvalidInputError("user does not exist")
    _check_password_policy(password, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(password))
    # A reset usually means the account may be in the wrong hands: end every
    # session and every app's access, wherever it is.
    await repo.revoke_user_sessions(conn, user.id)
    await repo.revoke_user_oauth_grants(conn, user.id)
    await _audit(conn, "identity.password_set", actor_id, "user", user.id)


async def change_password(
    conn: Conn,
    user_id: uuid.UUID,
    *,
    current: str,
    new: str,
    keep_session: str | None = None,
) -> None:
    """A user changes their own password; the current one is required.

    Every other session of the user ends, and so does every app's access;
    `keep_session` (the one making the change) stays logged in.
    """
    user = await repo.get_user(conn, user_id)
    if user is None or user.status is not Status.ACTIVE:
        raise NotAllowedError("not allowed")
    stored = await repo.get_password_hash(conn, user.id)
    if stored is None or not await passwords.verify_password(stored, current):
        raise NotAllowedError("current password is wrong")
    _check_password_policy(new, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(new))
    keep = None if keep_session is None else _hash_token(keep_session)
    await repo.revoke_user_sessions(conn, user.id, keep_token_hash=keep)
    await repo.revoke_user_oauth_grants(conn, user.id)
    await _audit(conn, "identity.password_changed", user.id, "user", user.id)


async def verify_password(conn: Conn, username: str, password: str) -> User | None:
    """The user if `password` is theirs and the account is active, else None.

    Every failure takes about the same time and gives the same answer, so
    the result reveals nothing about which usernames exist.
    """
    if len(password) > passwords.MAX_LENGTH:
        return None
    user = await repo.get_user_by_username(conn, username.lower())
    stored = None if user is None else await repo.get_password_hash(conn, user.id)
    if user is None or stored is None:
        await passwords.verify_against_dummy(password)
        return None
    if not await passwords.verify_password(stored, password):
        return None
    if user.status is not Status.ACTIVE:
        return None
    if passwords.needs_rehash(stored):
        # Parameters were raised since this hash was made: upgrade it now,
        # while the plaintext is at hand.
        await repo.set_password_hash(
            conn, user.id, await passwords.hash_password(password)
        )
    return user


# --- sessions -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LoginResult:
    user: User
    token: str  # for the cookie only: never log or store it


@dataclass(frozen=True, slots=True)
class MfaChallenge:
    """Password correct, second factor still needed: no session yet."""

    challenge_token: str  # for the __Host-mfa cookie only: never log it


async def login(
    conn: Conn,
    username: str,
    password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
    user_agent: str,
    previous_token: str | None = None,
) -> LoginResult | MfaChallenge | None:
    """Check the password; a session, a challenge for the code, or None.

    Always a new session, and `previous_token` (a session the browser had
    before) is revoked: a session id known before login, for example one
    planted by an attacker, never becomes a logged-in session (fixation).

    Raises TooManyAttemptsError while recent failures for this username or
    address require a wait; such an attempt is not counted itself.
    """
    digest = _username_digest(username)
    await _check_throttle(conn, digest, ip)
    user = await verify_password(conn, username, password)
    if user is None:
        await _record_failure(conn, digest, ip)
        await _audit_failed_login(conn, username, ip)
        return None
    if previous_token is not None:
        await repo.revoke_session(conn, _hash_token(previous_token))
    if await has_totp(conn, user.id):
        # Failures are not reset yet: with only the password, someone could
        # otherwise reset the count of wrong codes as often as they like.
        await repo.purge_challenges(conn)
        token = secrets.token_urlsafe(32)
        await repo.insert_challenge(
            conn, user.id, _hash_token(token), CHALLENGE_LIFETIME
        )
        return MfaChallenge(challenge_token=token)
    await repo.delete_login_failures(conn, digest)
    return await _start_session(conn, user, ip, user_agent, {})


async def complete_mfa(
    conn: Conn,
    key: Secret,
    challenge_token: str,
    code: str,
    *,
    ip: IPv4Address | IPv6Address | None,
    user_agent: str,
) -> LoginResult | None:
    """Check the TOTP code for a challenge; the session, or None if wrong.

    Raises ChallengeExpiredError when the challenge cannot be used (unknown,
    used, expired, or the user disabled since), and TooManyAttemptsError
    like login(). Wrong codes count as failed logins for the username.
    """
    if not challenge_token or len(challenge_token) > MAX_TOKEN_LENGTH:
        raise ChallengeExpiredError
    token_hash = _hash_token(challenge_token)
    user_id = await repo.find_challenge(conn, token_hash)
    user = None if user_id is None else await repo.get_user(conn, user_id)
    if user is None or user.status is not Status.ACTIVE:
        raise ChallengeExpiredError
    digest = _username_digest(user.username)
    await _check_throttle(conn, digest, ip)
    found = await repo.get_totp(conn, user.id)
    if found is None or not found.confirmed:
        raise ChallengeExpiredError  # MFA was reset in the meantime
    method = await _second_factor(conn, key, user.id, found.secret_ciphertext, code)
    if method is None:
        await _record_failure(conn, digest, ip)
        await record(
            conn,
            AuditEvent(
                action="identity.mfa_failed",
                outcome=Outcome.FAILURE,
                target_type="user",
                target_id=str(user.id),
                ip=ip,
            ),
        )
        return None
    if not await repo.use_challenge(conn, token_hash):
        raise ChallengeExpiredError  # used by a parallel request
    await repo.delete_login_failures(conn, digest)
    return await _start_session(conn, user, ip, user_agent, {"mfa": method})


async def _second_factor(
    conn: Conn, key: Secret, user_id: uuid.UUID, ciphertext: bytes, code: str
) -> str | None:
    """Which factor `code` proves ("totp" or "recovery_code"), or None.

    Either way the code is used up in one statement: no code works twice.
    """
    if totp.CODE.fullmatch(code.replace(" ", "")):
        secret = totp.decrypt(key, user_id, ciphertext)
        step = totp.matching_step(secret, code, time.time())
        if step is not None and await repo.use_totp_step(conn, user_id, step):
            return "totp"
        return None
    code_hash = recovery.digest(code)
    if code_hash is not None and await repo.use_recovery_code(conn, user_id, code_hash):
        return "recovery_code"
    return None


async def _start_session(
    conn: Conn,
    user: User,
    ip: IPv4Address | IPv6Address | None,
    user_agent: str,
    details: dict[str, str],
) -> LoginResult:
    token = secrets.token_urlsafe(32)
    await repo.insert_session(
        conn,
        user.id,
        _hash_token(token),
        ip,
        user_agent[:MAX_USER_AGENT_LENGTH],
        SESSION_LIFETIME,
    )
    await _audit(conn, "identity.login", user.id, "user", user.id, details, ip=ip)
    return LoginResult(user=user, token=token)


async def _password_matches(conn: Conn, user_id: uuid.UUID, password: str) -> bool:
    stored = await repo.get_password_hash(conn, user_id)
    return stored is not None and await passwords.verify_password(stored, password)


async def _record_failure(
    conn: Conn, digest: bytes | None, ip: IPv4Address | IPv6Address | None
) -> None:
    await repo.purge_login_failures(conn, THROTTLE_WINDOW)
    await repo.insert_login_failure(conn, digest, ip)


async def resolve_session(conn: Conn, token: str) -> User | None:
    """The user a session token belongs to, if the session is still valid."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    found = await repo.find_active_session(
        conn, _hash_token(token), SESSION_IDLE_TIMEOUT
    )
    if found is None:
        return None
    session_id, user_id, idle_for = found
    if idle_for > SESSION_TOUCH_INTERVAL:
        await repo.touch_session(conn, session_id)
    return await repo.get_user(conn, user_id)


async def logout(conn: Conn, token: str) -> None:
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return
    user_id = await repo.revoke_session(conn, _hash_token(token))
    if user_id is not None:
        await _audit(conn, "identity.logout", user_id, "user", user_id)


async def _check_throttle(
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
        raise TooManyAttemptsError(math.ceil(wait.total_seconds()))


def _remaining_wait(found: tuple[int, timedelta | None], free: int) -> timedelta:
    failures, since_last = found
    if failures < free or since_last is None:
        return timedelta(0)
    # Cap the exponent too: 2**failures would grow without bound.
    delay = min(timedelta(seconds=2 ** min(failures - free, 20)), MAX_THROTTLE_DELAY)
    return max(delay - since_last, timedelta(0))


def _username_digest(username: str) -> bytes:
    # A digest, never the typed text: that may be a password typed into the
    # wrong field. Lowercased like the lookup, so case gives no extra tries.
    return hashlib.sha256(username.lower().encode()).digest()


def _hash_token(token: str) -> bytes:
    # A plain SHA-256 is enough: the token is 256 random bits, so unlike a
    # password there is nothing to guess and no need for a slow hash.
    return hashlib.sha256(token.encode()).digest()


async def _audit_failed_login(
    conn: Conn, username: str, ip: IPv4Address | IPv6Address | None
) -> None:
    # Name the account only if it exists. The typed username itself is never
    # stored: people sometimes type their password into that field.
    known = await repo.get_user_by_username(conn, username.lower()[:MAX_TOKEN_LENGTH])
    event = AuditEvent(
        action="identity.login_failed",
        outcome=Outcome.FAILURE,
        target_type=None if known is None else "user",
        target_id=None if known is None else str(known.id),
        ip=ip,
    )
    await record(conn, event)


# --- two-step verification: TOTP (only for the user themselves) -------------


@dataclass(frozen=True, slots=True)
class TotpEnrollment:
    secret: str  # shown once, for the authenticator app: never log or store it
    uri: str


async def begin_totp(conn: Conn, key: Secret, user_id: uuid.UUID) -> TotpEnrollment:
    """A fresh, not yet active secret; replaces an earlier unconfirmed one.

    An active secret is never replaced here: changing the factor must go
    through disabling it, with its own checks.
    """
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise NotAllowedError("not allowed")
    secret = totp.new_secret()
    if not await repo.set_pending_totp(
        conn, user_id, totp.encrypt(key, user_id, secret)
    ):
        raise ConflictError("two-step verification is already set up")
    return TotpEnrollment(secret=secret, uri=totp.enrollment_uri(secret, user.username))


async def confirm_totp(
    conn: Conn, key: Secret, user_id: uuid.UUID, code: str
) -> list[str]:
    """Activate the pending secret, if `code` proves the app has it.

    Returns the new recovery codes: show them once, never store or log them.
    """
    found = await repo.get_totp(conn, user_id)
    if found is None or found.confirmed:
        raise InvalidInputError("start setting up two-step verification first")
    secret = totp.decrypt(key, user_id, found.secret_ciphertext)
    step = totp.matching_step(secret, code, time.time())
    if step is None:
        raise InvalidInputError("the code is not correct")
    if not await repo.confirm_totp(conn, user_id, step):
        # Confirmed by a parallel request in the meantime.
        raise InvalidInputError("start setting up two-step verification first")
    await _audit(conn, "identity.mfa_enabled", user_id, "user", user_id)
    return await _issue_recovery_codes(conn, user_id)


async def regenerate_recovery_codes(
    conn: Conn,
    user_id: uuid.UUID,
    password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> list[str] | None:
    """New recovery codes (the old ones stop working); None if the password
    is wrong. The password is asked again, so a stolen session alone cannot
    issue codes. None rather than an error, so the failure is committed."""
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise NotAllowedError("not allowed")
    if not await has_totp(conn, user_id):
        raise InvalidInputError("turn on two-step verification first")
    digest = _username_digest(user.username)
    await _check_throttle(conn, digest, ip)
    if not await _password_matches(conn, user_id, password):
        await _record_failure(conn, digest, ip)
        return None
    return await _issue_recovery_codes(conn, user_id)


async def disable_totp(
    conn: Conn,
    key: Secret,
    user_id: uuid.UUID,
    password: str,
    code: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Turn two-step verification off; False if password or code is wrong.

    Both are asked, so a stolen session alone cannot remove the factor. The
    code may be a recovery code (phone lost, still logged in). False rather
    than an error, so the failure is committed and counts for throttling.
    """
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise NotAllowedError("not allowed")
    found = await repo.get_totp(conn, user_id)
    if found is None or not found.confirmed:
        raise InvalidInputError("two-step verification is not turned on")
    digest = _username_digest(user.username)
    await _check_throttle(conn, digest, ip)
    password_ok = await _password_matches(conn, user_id, password)
    # The code is only checked (and used up) once the password is right.
    method = (
        await _second_factor(conn, key, user_id, found.secret_ciphertext, code)
        if password_ok
        else None
    )
    if method is None:
        await _record_failure(conn, digest, ip)
        return False
    await repo.delete_mfa(conn, user_id)
    await _audit(conn, "identity.mfa_disabled", user_id, "user", user_id)
    return True


async def reset_mfa(conn: Conn, actor_id: uuid.UUID | None, user_id: uuid.UUID) -> None:
    """Remove someone's second factors (TOTP, recovery codes, passkeys) and
    log them out everywhere.

    For a lost phone without recovery codes. `actor_id` must be a platform
    admin other than the user; None means the server's operator (the
    reset-mfa command), who already has full access to the database.
    """
    if actor_id is not None:
        await _authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
        if actor_id == user_id:
            # Otherwise a stolen admin session could strip the admin's own
            # factor; an admin's own reset goes through the operator.
            raise NotAllowedError("not allowed")
    if await repo.get_user(conn, user_id) is None:
        raise InvalidInputError("user does not exist")
    await repo.delete_mfa(conn, user_id)
    # Whoever has the lost phone may also have a session or an app on it.
    await repo.revoke_user_sessions(conn, user_id)
    await repo.revoke_user_oauth_grants(conn, user_id)
    await _audit(conn, "identity.mfa_reset", actor_id, "user", user_id)


async def find_user(conn: Conn, username: str) -> User | None:
    """For operator commands; not for the web, where it would leak who exists."""
    return await repo.get_user_by_username(conn, username.lower())


async def recovery_codes_left(conn: Conn, user_id: uuid.UUID) -> int:
    return await repo.count_unused_recovery_codes(conn, user_id)


async def _issue_recovery_codes(conn: Conn, user_id: uuid.UUID) -> list[str]:
    codes = recovery.new_codes()
    hashes = [recovery.digest(code) for code in codes]
    await repo.replace_recovery_codes(conn, user_id, [h for h in hashes if h])
    await _audit(conn, "identity.recovery_codes_created", user_id, "user", user_id)
    return codes


async def pending_totp(
    conn: Conn, key: Secret, user_id: uuid.UUID
) -> TotpEnrollment | None:
    """The unconfirmed secret again (after a typo), never an active one."""
    found = await repo.get_totp(conn, user_id)
    user = await repo.get_user(conn, user_id)
    if found is None or found.confirmed or user is None:
        return None
    secret = totp.decrypt(key, user_id, found.secret_ciphertext)
    return TotpEnrollment(secret=secret, uri=totp.enrollment_uri(secret, user.username))


async def has_totp(conn: Conn, user_id: uuid.UUID) -> bool:
    found = await repo.get_totp(conn, user_id)
    return found is not None and found.confirmed


# --- passkeys (only for the user themselves) --------------------------------


async def begin_passkey(
    conn: Conn,
    rp: passkeys.RelyingParty,
    user_id: uuid.UUID,
    password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> str | None:
    """Options (JSON) for adding a passkey; None if the password is wrong.

    The password is asked again, so a stolen session alone cannot add a
    passkey of its own. None rather than an error, so the failure is
    committed and counts for throttling.
    """
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise NotAllowedError("not allowed")
    digest = _username_digest(user.username)
    await _check_throttle(conn, digest, ip)
    if not await _password_matches(conn, user_id, password):
        await _record_failure(conn, digest, ip)
        return None
    challenge = passkeys.new_challenge()
    await repo.set_registration_challenge(conn, user_id, challenge, CHALLENGE_LIFETIME)
    return passkeys.registration_options(
        rp,
        user_id=user.id,
        username=user.username,
        display_name=user.display_name,
        challenge=challenge,
        exclude=await repo.list_passkey_credential_ids(conn, user_id),
    )


async def finish_passkey(
    conn: Conn,
    rp: passkeys.RelyingParty,
    user_id: uuid.UUID,
    name: str,
    response: str,
) -> None:
    """Store the passkey the device made for the options of begin_passkey.

    The challenge is used up here; after a failed attempt the caller's
    rollback restores it, so a retry needs no new password.
    """
    clean_name = _check_passkey_name(name)
    challenge = await repo.take_registration_challenge(conn, user_id)
    if challenge is None:
        raise InvalidInputError("start adding the passkey again")
    try:
        verified = passkeys.verify_registration(rp, response, challenge)
    except passkeys.InvalidPasskeyError:
        raise InvalidInputError("the passkey could not be verified") from None
    async with _conflicts_as_errors(conn):
        await repo.insert_passkey(
            conn,
            user_id,
            clean_name,
            verified.credential_id,
            verified.public_key,
            verified.sign_count,
        )
    await _audit(conn, "identity.passkey_added", user_id, "user", user_id)


@dataclass(frozen=True, slots=True)
class PasskeyLoginStart:
    token: str  # for the __Host-passkey cookie only: never log it
    options: str  # JSON for navigator.credentials.get()


async def begin_passkey_login(
    conn: Conn, rp: passkeys.RelyingParty
) -> PasskeyLoginStart:
    """A challenge for a passkey login, bound to the browser by `token`."""
    await repo.purge_passkey_login_challenges(conn)
    token = secrets.token_urlsafe(32)
    challenge = passkeys.new_challenge()
    await repo.insert_passkey_login_challenge(
        conn, _hash_token(token), challenge, CHALLENGE_LIFETIME
    )
    return PasskeyLoginStart(
        token=token, options=passkeys.authentication_options(rp, challenge)
    )


async def complete_passkey_login(
    conn: Conn,
    rp: passkeys.RelyingParty,
    token: str,
    response: str,
    *,
    ip: IPv4Address | IPv6Address | None,
    user_agent: str,
    previous_token: str | None = None,
) -> LoginResult | None:
    """A session if the passkey's answer verifies; None if it does not.

    A verified passkey is two factors (the device, and the fingerprint or
    PIN it checked), so no TOTP code follows. The challenge is used up
    either way. Raises ChallengeExpiredError for an unknown, used or
    expired challenge, and TooManyAttemptsError like login().
    """
    if not token or len(token) > MAX_TOKEN_LENGTH:
        raise ChallengeExpiredError
    challenge = await repo.take_passkey_login_challenge(conn, _hash_token(token))
    if challenge is None:
        raise ChallengeExpiredError
    await _check_throttle(conn, None, ip)
    user = await _verified_passkey_user(conn, rp, response, challenge, ip)
    if user is None:
        return None
    if previous_token is not None:
        await repo.revoke_session(conn, _hash_token(previous_token))
    await repo.delete_login_failures(conn, _username_digest(user.username))
    return await _start_session(conn, user, ip, user_agent, {"mfa": "passkey"})


async def _verified_passkey_user(
    conn: Conn,
    rp: passkeys.RelyingParty,
    response: str,
    challenge: bytes,
    ip: IPv4Address | IPv6Address | None,
) -> User | None:
    try:
        credential_id, user_handle = passkeys.claimed_identity(response)
    except passkeys.InvalidPasskeyError:
        await _passkey_failed(conn, None, ip)
        return None
    stored = await repo.find_passkey(conn, credential_id)
    user = None if stored is None else await repo.get_user(conn, stored.user_id)
    if (
        stored is None
        or user is None
        or user.status is not Status.ACTIVE
        # The passkey must belong to the user it claims to log in.
        or user_handle != user.id.bytes
    ):
        await _passkey_failed(conn, user, ip)
        return None
    try:
        new_count = passkeys.verify_authentication(
            rp, response, challenge, stored.public_key
        )
    except passkeys.InvalidPasskeyError:
        await _passkey_failed(conn, user, ip)
        return None
    # A counter that does not go up, while it is in use, means a copy of the
    # key exists somewhere. Synced passkeys always report 0: that is fine.
    if (new_count > 0 or stored.sign_count > 0) and new_count <= stored.sign_count:
        await record(
            conn,
            AuditEvent(
                action="identity.passkey_clone_suspected",
                outcome=Outcome.FAILURE,
                target_type="user",
                target_id=str(user.id),
                ip=ip,
            ),
        )
        await _passkey_failed(conn, user, ip)
        return None
    await repo.record_passkey_use(conn, stored.id, new_count)
    return user


async def _passkey_failed(
    conn: Conn, user: User | None, ip: IPv4Address | IPv6Address | None
) -> None:
    digest = None if user is None else _username_digest(user.username)
    await _record_failure(conn, digest, ip)
    await record(
        conn,
        AuditEvent(
            action="identity.login_failed",
            outcome=Outcome.FAILURE,
            target_type=None if user is None else "user",
            target_id=None if user is None else str(user.id),
            ip=ip,
            details={"method": "passkey"},
        ),
    )


async def remove_passkey(
    conn: Conn,
    user_id: uuid.UUID,
    passkey_id: uuid.UUID,
    password: str,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Remove one of the user's own passkeys; False if the password is wrong.

    The password is asked again, so a stolen session alone cannot remove
    passkeys. False rather than an error, so the failure is committed.
    """
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise NotAllowedError("not allowed")
    digest = _username_digest(user.username)
    await _check_throttle(conn, digest, ip)
    if not await repo.passkey_belongs_to(conn, user_id, passkey_id):
        # The same answer for someone else's passkey and for none at all.
        raise InvalidInputError("passkey does not exist")
    if not await _password_matches(conn, user_id, password):
        await _record_failure(conn, digest, ip)
        return False
    await repo.delete_passkey(conn, user_id, passkey_id)
    await _audit(
        conn,
        "identity.passkey_removed",
        user_id,
        "user",
        user_id,
        {"passkey": str(passkey_id)},
    )
    return True


async def has_mfa(conn: Conn, user_id: uuid.UUID) -> bool:
    """Whether the user has any second factor: TOTP or a passkey."""
    return await has_totp(conn, user_id) or await repo.has_passkey(conn, user_id)


async def list_passkeys(conn: Conn, user_id: uuid.UUID) -> list[Passkey]:
    return await repo.list_passkeys(conn, user_id)


def _check_passkey_name(name: str) -> str:
    clean = name.strip()
    if not 1 <= len(clean) <= MAX_PASSKEY_NAME or any(
        unicodedata.category(c).startswith("C") for c in clean
    ):
        raise InvalidInputError(
            f"name the passkey with 1-{MAX_PASSKEY_NAME} characters"
        )
    return clean


# --- memberships (organization owners and admins) -------------------------


async def organization_for_member(
    conn: Conn, actor_id: uuid.UUID, slug: str
) -> Membership:
    """The organization and the actor's role in it, if the actor is in it."""
    organization = (
        await repo.get_organization_by_slug(conn, slug)
        if SLUG.fullmatch(slug)
        else None
    )
    if organization is None:
        raise UnknownOrganizationError
    actor = await repo.get_user(conn, actor_id)
    role = await repo.get_role(conn, organization.id, actor_id)
    if actor is None or actor.status is not Status.ACTIVE or role is None:
        raise UnknownOrganizationError(organization.id)
    return Membership(organization=organization, role=role)


async def list_members(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> list[Member]:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_VIEW)
    return await repo.list_members(conn, organization_id)


async def add_member_by_username(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    username: str,
    role: Role,
) -> None:
    """For the member pages, where the new member is typed as a username."""
    # Authorized before the lookup, so only those who may add members learn
    # whether a username exists.
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    user = await repo.get_user_by_username(conn, username.lower()[:MAX_TOKEN_LENGTH])
    if user is None:
        raise UnknownUserError
    await add_member(conn, actor_id, organization_id, user.id, role)


async def add_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    if role is Role.OWNER:
        _authorize(
            actor_role,
            OrganizationPermission.OWNERS_MANAGE,
            "only an owner can add an owner",
        )
    if await repo.get_user(conn, user_id) is None:
        raise InvalidInputError("user does not exist")
    async with _conflicts_as_errors(conn):
        await repo.insert_membership(conn, organization_id, user_id, role)
    await _audit(
        conn, "identity.member_added", actor_id, "user", user_id, {"role": role.value}
    )


async def change_role(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    current = await _require_member(conn, organization_id, user_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    if Role.OWNER in (current, role):
        _authorize(
            actor_role,
            OrganizationPermission.OWNERS_MANAGE,
            "only an owner can change an owner",
        )
    if current is Role.OWNER and role is not Role.OWNER:
        await _refuse_last_owner(conn, organization_id)
    await repo.update_role(conn, organization_id, user_id, role)
    await _audit(
        conn,
        "identity.member_role_changed",
        actor_id,
        "user",
        user_id,
        {"old_role": current.value, "new_role": role.value},
    )


async def remove_member(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Owners and admins remove others; anyone may leave on their own."""
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    current = await _require_member(conn, organization_id, user_id)
    if actor_id != user_id:
        _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
        if current is Role.OWNER:
            _authorize(
                actor_role,
                OrganizationPermission.OWNERS_MANAGE,
                "only an owner can remove an owner",
            )
    if current is Role.OWNER:
        await _refuse_last_owner(conn, organization_id)
    await repo.delete_membership(conn, organization_id, user_id)
    await _audit(
        conn,
        "identity.member_removed",
        actor_id,
        "user",
        user_id,
        {"role": current.value},
    )


# --- groups (organization owners and admins) -----------------------------------


async def list_groups(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> list[GroupWithMembers]:
    """Every member may see them, as they see the member list."""
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_VIEW)
    pairs = await repo.list_group_members(conn, organization_id)
    return [
        GroupWithMembers(
            group=group,
            members=tuple(member for gid, member in pairs if gid == group.id),
        )
        for group in await repo.list_groups(conn, organization_id)
    ]


async def create_group(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID, name: str
) -> Group:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    if not SLUG.fullmatch(name):
        raise InvalidInputError(
            "a group name is 2-40 lowercase letters, digits or hyphens"
        )
    group = Group(id=uuid.uuid7(), organization_id=organization_id, name=name)
    async with _conflicts_as_errors(conn):
        await repo.insert_group(conn, group)
    await _audit(
        conn, "identity.group_created", actor_id, "group", group.id, {"name": name}
    )
    return group


async def delete_group(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID, group_id: uuid.UUID
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    if await repo.group_required_by_a_client(conn, group.id):
        # The database refuses as well (RESTRICT); this says why.
        raise ConflictError("an app requires this group")
    await repo.delete_group(conn, organization_id, group.id)
    await _audit(
        conn,
        "identity.group_deleted",
        actor_id,
        "group",
        group.id,
        {"name": group.name},
    )


async def add_group_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    await _require_member(conn, organization_id, user_id)
    async with _conflicts_as_errors(conn):
        await repo.insert_group_membership(conn, organization_id, group.id, user_id)
    await _audit(
        conn,
        "identity.group_member_added",
        actor_id,
        "user",
        user_id,
        {"group": str(group.id)},
    )


async def remove_group_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    if not await repo.delete_group_membership(conn, organization_id, group.id, user_id):
        raise InvalidInputError("user is not in the group")
    await _audit(
        conn,
        "identity.group_member_removed",
        actor_id,
        "user",
        user_id,
        {"group": str(group.id)},
    )


async def _require_group(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID
) -> Group:
    group = await repo.get_group(conn, organization_id, group_id)
    if group is None:
        raise InvalidInputError("no such group in this organization")
    return group


# --- helpers ----------------------------------------------------------------


async def purge_expired(conn: Conn) -> None:
    """The daily clean-up of identity: whatever can no longer be used.

    Most of these are also purged on the way, when new rows are written; this
    catches the tables nobody writes to for a while.
    """
    await repo.purge_sessions(conn)
    await repo.purge_challenges(conn)
    await repo.purge_passkey_login_challenges(conn)
    await repo.purge_login_failures(conn, THROTTLE_WINDOW)
    await repo.purge_authorization_codes(conn)
    await repo.purge_access_tokens(conn)
    await repo.purge_refresh_families(conn)
    await repo.purge_consents(conn)


async def _authorize_platform(
    conn: Conn, actor_id: uuid.UUID, permission: PlatformPermission
) -> User:
    """The actor, who must be active and hold `permission` on the platform.

    Read from the database on every call, never from what the caller says:
    a role taken away counts immediately.
    """
    actor = await repo.get_user(conn, actor_id)
    if (
        actor is None
        or actor.status is not Status.ACTIVE
        or not platform_allows(
            is_platform_admin=actor.is_platform_admin, permission=permission
        )
    ):
        raise NotAllowedError("not allowed")
    return actor


def _authorize(
    role: Role | None, permission: OrganizationPermission, message: str = "not allowed"
) -> None:
    if not role_allows(role, permission):
        raise NotAllowedError(message)


async def _lock_and_get_actor_role(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> Role:
    # Lock first: every check below then sees a membership list that cannot
    # change until this transaction ends. An unknown organization gives the
    # same answer as one the actor is not in, so ids cannot be probed.
    if not await repo.lock_organization(conn, organization_id):
        raise NotAllowedError("not allowed")
    actor = await repo.get_user(conn, actor_id)
    role = await repo.get_role(conn, organization_id, actor_id)
    if actor is None or actor.status is not Status.ACTIVE or role is None:
        raise NotAllowedError("not allowed")
    return role


async def _require_member(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID
) -> Role:
    role = await repo.get_role(conn, organization_id, user_id)
    if role is None:
        raise InvalidInputError("user is not a member")
    return role


async def _refuse_last_owner(conn: Conn, organization_id: uuid.UUID) -> None:
    if await repo.count_owners(conn, organization_id) <= 1:
        raise LastOwnerError


def _check_password_policy(password: str, user: User) -> None:
    problem = passwords.policy_problem(password, username=user.username)
    if problem is not None:
        raise InvalidInputError(problem)


def _normalize_username(username: str) -> str:
    normalized = username.lower()
    if not USERNAME.fullmatch(normalized):
        raise InvalidInputError(
            "username must be 3-32 characters: a-z, 0-9, '.', '_' or '-'"
        )
    return normalized


def _normalize_email(email: str) -> str:
    normalized = email.lower()
    if len(normalized) > MAX_EMAIL_LENGTH or not EMAIL.fullmatch(normalized):
        raise InvalidInputError("email is not a valid address")
    return normalized


def _check_name(label: str, value: str) -> str:
    # isprintable() rejects newlines and control characters, which have no
    # place in a name and could disturb logs or pages that show it.
    if not 1 <= len(value) <= MAX_NAME_LENGTH or not value.isprintable():
        raise InvalidInputError(
            f"{label} must be 1-{MAX_NAME_LENGTH} printable characters"
        )
    return value


@asynccontextmanager
async def _conflicts_as_errors(conn: Conn) -> AsyncIterator[None]:
    """Runs the block in a savepoint and turns unique violations into ConflictError.

    The savepoint matters: a failed INSERT would otherwise abort the caller's
    whole transaction.
    """
    try:
        async with conn.transaction():
            yield
    except UniqueViolation as error:
        field = UNIQUE_FIELDS.get(error.diag.constraint_name or "", "value")
        raise ConflictError(f"{field} already exists") from None


async def _audit(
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
