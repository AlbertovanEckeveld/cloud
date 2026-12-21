"""Accounts: users, passwords, logging in (also with a passkey) and
sessions.

Every action checks the actor's rights here, against the database, and
records an audit event in the same transaction. Input is validated here
too, so callers other than HTTP routes get the same checks.
"""

import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.core.config import Secret
from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import credentials, passwords, repo
from cloud.modules.identity.mfa import passkeys
from cloud.modules.identity.mfa import repo as mfa_repo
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


USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}", re.ASCII)


# Deliberately loose: without a mail server the address cannot be verified
# anyway; this only rejects values that are clearly not an address.
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


MAX_EMAIL_LENGTH = 254


SESSION_LIFETIME = timedelta(days=30)  # absolute: then log in again


SESSION_IDLE_TIMEOUT = timedelta(hours=24)


# last_seen_at is refreshed at most this often: not one write per request.
SESSION_TOUCH_INTERVAL = timedelta(minutes=5)


MAX_USER_AGENT_LENGTH = 200


async def create_user(
    conn: Conn,
    actor_id: uuid.UUID,
    *,
    username: str,
    display_name: str,
    email: str | None = None,
    is_platform_admin: bool = False,
) -> User:
    await common.authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = User(
        id=uuid.uuid7(),
        username=normalize_username(username),
        display_name=common.check_name("display name", display_name),
        email=None if email is None else _normalize_email(email),
        status=Status.ACTIVE,
        is_platform_admin=is_platform_admin,
    )
    async with common.conflicts_as_errors(conn):
        await repo.insert_user(conn, user)
    await common.audit(conn, "identity.user_created", actor_id, "user", user.id)
    return user


async def bootstrap_admin(
    conn: Conn, *, username: str, display_name: str, password: str
) -> User:
    """Create the very first platform admin; refused once any admin exists.

    Run inside a transaction: the lock that makes concurrent bootstraps safe
    lasts until commit.
    """
    await repo.lock_bootstrap(conn)
    if await repo.platform_admin_exists(conn):
        raise errors.NotAllowedError("a platform admin already exists")
    user = User(
        id=uuid.uuid7(),
        username=normalize_username(username),
        display_name=common.check_name("display name", display_name),
        email=None,
        status=Status.ACTIVE,
        is_platform_admin=True,
    )
    _check_password_policy(password, user)
    async with common.conflicts_as_errors(conn):
        await repo.insert_user(conn, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(password))
    await common.audit(conn, "identity.admin_bootstrapped", None, "user", user.id)
    return user


async def set_password(
    conn: Conn, actor_id: uuid.UUID, user_id: uuid.UUID, password: str
) -> None:
    """A platform admin sets (resets) someone's password."""
    await common.authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
    user = await repo.get_user(conn, user_id)
    if user is None:
        raise errors.InvalidInputError("user does not exist")
    _check_password_policy(password, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(password))
    # A reset usually means the account may be in the wrong hands: end every
    # session and every app's access, wherever it is.
    await repo.revoke_user_sessions(conn, user.id)
    await oidc_repo.revoke_user_oauth_grants(conn, user.id)
    await common.audit(conn, "identity.password_set", actor_id, "user", user.id)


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
        raise errors.NotAllowedError("not allowed")
    stored = await repo.get_password_hash(conn, user.id)
    if stored is None or not await passwords.verify_password(stored, current):
        raise errors.NotAllowedError("current password is wrong")
    _check_password_policy(new, user)
    await repo.set_password_hash(conn, user.id, await passwords.hash_password(new))
    keep = None if keep_session is None else credentials.hash_token(keep_session)
    await repo.revoke_user_sessions(conn, user.id, keep_token_hash=keep)
    await oidc_repo.revoke_user_oauth_grants(conn, user.id)
    await common.audit(conn, "identity.password_changed", user.id, "user", user.id)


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
    digest = credentials.username_digest(username)
    await credentials.check_throttle(conn, digest, ip)
    user = await verify_password(conn, username, password)
    if user is None:
        await credentials.record_failure(conn, digest, ip)
        await credentials.audit_failed_login(conn, username, ip)
        return None
    if previous_token is not None:
        await repo.revoke_session(conn, credentials.hash_token(previous_token))
    if await mfa_service.has_totp(conn, user.id):
        # Failures are not reset yet: with only the password, someone could
        # otherwise reset the count of wrong codes as often as they like.
        await mfa_repo.purge_challenges(conn)
        token = secrets.token_urlsafe(32)
        await mfa_repo.insert_challenge(
            conn, user.id, credentials.hash_token(token), common.CHALLENGE_LIFETIME
        )
        return MfaChallenge(challenge_token=token)
    await repo.delete_login_failures(conn, digest)
    return await start_session(conn, user, ip, user_agent, {})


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
    if not challenge_token or len(challenge_token) > common.MAX_TOKEN_LENGTH:
        raise errors.ChallengeExpiredError
    token_hash = credentials.hash_token(challenge_token)
    user_id = await mfa_repo.find_challenge(conn, token_hash)
    user = None if user_id is None else await repo.get_user(conn, user_id)
    if user is None or user.status is not Status.ACTIVE:
        raise errors.ChallengeExpiredError
    digest = credentials.username_digest(user.username)
    await credentials.check_throttle(conn, digest, ip)
    found = await mfa_repo.get_totp(conn, user.id)
    if found is None or not found.confirmed:
        raise errors.ChallengeExpiredError  # MFA was reset in the meantime
    method = await mfa_service.second_factor(
        conn, key, user.id, found.secret_ciphertext, code
    )
    if method is None:
        await credentials.record_failure(conn, digest, ip)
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
    if not await mfa_repo.use_challenge(conn, token_hash):
        raise errors.ChallengeExpiredError  # used by a parallel request
    await repo.delete_login_failures(conn, digest)
    return await start_session(conn, user, ip, user_agent, {"mfa": method})


async def start_session(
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
        credentials.hash_token(token),
        ip,
        user_agent[:MAX_USER_AGENT_LENGTH],
        SESSION_LIFETIME,
    )
    await common.audit(conn, "identity.login", user.id, "user", user.id, details, ip=ip)
    return LoginResult(user=user, token=token)


async def resolve_session(conn: Conn, token: str) -> User | None:
    """The user a session token belongs to, if the session is still valid."""
    if not token or len(token) > common.MAX_TOKEN_LENGTH:
        return None
    found = await repo.find_active_session(
        conn, credentials.hash_token(token), SESSION_IDLE_TIMEOUT
    )
    if found is None:
        return None
    session_id, user_id, idle_for = found
    if idle_for > SESSION_TOUCH_INTERVAL:
        await repo.touch_session(conn, session_id)
    return await repo.get_user(conn, user_id)


async def logout(conn: Conn, token: str) -> None:
    if not token or len(token) > common.MAX_TOKEN_LENGTH:
        return
    user_id = await repo.revoke_session(conn, credentials.hash_token(token))
    if user_id is not None:
        await common.audit(conn, "identity.logout", user_id, "user", user_id)


async def find_user(conn: Conn, username: str) -> User | None:
    """For operator commands; not for the web, where it would leak who exists."""
    return await repo.get_user_by_username(conn, username.lower())


@dataclass(frozen=True, slots=True)
class PasskeyLoginStart:
    token: str  # for the __Host-passkey cookie only: never log it
    options: str  # JSON for navigator.credentials.get()


async def begin_passkey_login(
    conn: Conn, rp: passkeys.RelyingParty
) -> PasskeyLoginStart:
    """A challenge for a passkey login, bound to the browser by `token`."""
    await mfa_repo.purge_passkey_login_challenges(conn)
    token = secrets.token_urlsafe(32)
    challenge = passkeys.new_challenge()
    await mfa_repo.insert_passkey_login_challenge(
        conn, credentials.hash_token(token), challenge, common.CHALLENGE_LIFETIME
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
    if not token or len(token) > common.MAX_TOKEN_LENGTH:
        raise errors.ChallengeExpiredError
    challenge = await mfa_repo.take_passkey_login_challenge(
        conn, credentials.hash_token(token)
    )
    if challenge is None:
        raise errors.ChallengeExpiredError
    await credentials.check_throttle(conn, None, ip)
    user = await _verified_passkey_user(conn, rp, response, challenge, ip)
    if user is None:
        return None
    if previous_token is not None:
        await repo.revoke_session(conn, credentials.hash_token(previous_token))
    await repo.delete_login_failures(conn, credentials.username_digest(user.username))
    return await start_session(conn, user, ip, user_agent, {"mfa": "passkey"})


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
    stored = await mfa_repo.find_passkey(conn, credential_id)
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
    await mfa_repo.record_passkey_use(conn, stored.id, new_count)
    return user


async def _passkey_failed(
    conn: Conn, user: User | None, ip: IPv4Address | IPv6Address | None
) -> None:
    digest = None if user is None else credentials.username_digest(user.username)
    await credentials.record_failure(conn, digest, ip)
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


def _check_password_policy(password: str, user: User) -> None:
    problem = passwords.policy_problem(password, username=user.username)
    if problem is not None:
        raise errors.InvalidInputError(problem)


def normalize_username(username: str) -> str:
    normalized = username.lower()
    if not USERNAME.fullmatch(normalized):
        raise errors.InvalidInputError(
            "username must be 3-32 characters: a-z, 0-9, '.', '_' or '-'"
        )
    return normalized


def _normalize_email(email: str) -> str:
    normalized = email.lower()
    if len(normalized) > MAX_EMAIL_LENGTH or not EMAIL.fullmatch(normalized):
        raise errors.InvalidInputError("email is not a valid address")
    return normalized
