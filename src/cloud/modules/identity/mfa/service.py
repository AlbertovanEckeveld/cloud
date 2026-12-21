"""Two-step verification of one's own account: TOTP, recovery codes and
passkeys. Only ever for the user themselves.
"""

import time
import unicodedata
import uuid
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import credentials
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.mfa import passkeys, recovery, repo, totp
from cloud.modules.identity.models import (
    Passkey,
)
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.permissions import (
    PlatformPermission,
)

type Conn = AsyncConnection[TupleRow]


MAX_PASSKEY_NAME = 50


@dataclass(frozen=True, slots=True)
class TotpEnrollment:
    secret: str  # shown once, for the authenticator app: never log or store it
    uri: str


async def begin_totp(conn: Conn, key: Secret, user_id: uuid.UUID) -> TotpEnrollment:
    """A fresh, not yet active secret; replaces an earlier unconfirmed one.

    An active secret is never replaced here: changing the factor must go
    through disabling it, with its own checks.
    """
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.NotAllowedError("not allowed")
    secret = totp.new_secret()
    if not await repo.set_pending_totp(
        conn, user_id, totp.encrypt(key, user_id, secret)
    ):
        raise errors.ConflictError("two-step verification is already set up")
    return TotpEnrollment(secret=secret, uri=totp.enrollment_uri(secret, user.username))


async def confirm_totp(
    conn: Conn, key: Secret, user_id: uuid.UUID, code: str
) -> list[str]:
    """Activate the pending secret, if `code` proves the app has it.

    Returns the new recovery codes: show them once, never store or log them.
    """
    found = await repo.get_totp(conn, user_id)
    if found is None or found.confirmed:
        raise errors.InvalidInputError("start setting up two-step verification first")
    secret = totp.decrypt(key, user_id, found.secret_ciphertext)
    step = totp.matching_step(secret, code, time.time())
    if step is None:
        raise errors.InvalidInputError("the code is not correct")
    if not await repo.confirm_totp(conn, user_id, step):
        # Confirmed by a parallel request in the meantime.
        raise errors.InvalidInputError("start setting up two-step verification first")
    await common.audit(conn, "identity.mfa_enabled", user_id, "user", user_id)
    return await issue_recovery_codes(conn, user_id)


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
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.NotAllowedError("not allowed")
    if not await has_totp(conn, user_id):
        raise errors.InvalidInputError("turn on two-step verification first")
    digest = credentials.username_digest(user.username)
    await credentials.check_throttle(conn, digest, ip)
    if not await credentials.password_matches(conn, user_id, password):
        await credentials.record_failure(conn, digest, ip)
        return None
    return await issue_recovery_codes(conn, user_id)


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
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.NotAllowedError("not allowed")
    found = await repo.get_totp(conn, user_id)
    if found is None or not found.confirmed:
        raise errors.InvalidInputError("two-step verification is not turned on")
    digest = credentials.username_digest(user.username)
    await credentials.check_throttle(conn, digest, ip)
    password_ok = await credentials.password_matches(conn, user_id, password)
    # The code is only checked (and used up) once the password is right.
    method = (
        await second_factor(conn, key, user_id, found.secret_ciphertext, code)
        if password_ok
        else None
    )
    if method is None:
        await credentials.record_failure(conn, digest, ip)
        return False
    await repo.delete_mfa(conn, user_id)
    await common.audit(conn, "identity.mfa_disabled", user_id, "user", user_id)
    return True


async def reset_mfa(conn: Conn, actor_id: uuid.UUID | None, user_id: uuid.UUID) -> None:
    """Remove someone's second factors (TOTP, recovery codes, passkeys) and
    log them out everywhere.

    For a lost phone without recovery codes. `actor_id` must be a platform
    admin other than the user; None means the server's operator (the
    reset-mfa command), who already has full access to the database.
    """
    if actor_id is not None:
        await common.authorize_platform(conn, actor_id, PlatformPermission.USERS_MANAGE)
        if actor_id == user_id:
            # Otherwise a stolen admin session could strip the admin's own
            # factor; an admin's own reset goes through the operator.
            raise errors.NotAllowedError("not allowed")
    if await accounts_repo.get_user(conn, user_id) is None:
        raise errors.InvalidInputError("user does not exist")
    await repo.delete_mfa(conn, user_id)
    # Whoever has the lost phone may also have a session or an app on it.
    await accounts_repo.revoke_user_sessions(conn, user_id)
    await oidc_repo.revoke_user_oauth_grants(conn, user_id)
    await common.audit(conn, "identity.mfa_reset", actor_id, "user", user_id)


async def recovery_codes_left(conn: Conn, user_id: uuid.UUID) -> int:
    return await repo.count_unused_recovery_codes(conn, user_id)


async def issue_recovery_codes(conn: Conn, user_id: uuid.UUID) -> list[str]:
    codes = recovery.new_codes()
    hashes = [recovery.digest(code) for code in codes]
    await repo.replace_recovery_codes(conn, user_id, [h for h in hashes if h])
    await common.audit(
        conn, "identity.recovery_codes_created", user_id, "user", user_id
    )
    return codes


async def pending_totp(
    conn: Conn, key: Secret, user_id: uuid.UUID
) -> TotpEnrollment | None:
    """The unconfirmed secret again (after a typo), never an active one."""
    found = await repo.get_totp(conn, user_id)
    user = await accounts_repo.get_user(conn, user_id)
    if found is None or found.confirmed or user is None:
        return None
    secret = totp.decrypt(key, user_id, found.secret_ciphertext)
    return TotpEnrollment(secret=secret, uri=totp.enrollment_uri(secret, user.username))


async def has_totp(conn: Conn, user_id: uuid.UUID) -> bool:
    found = await repo.get_totp(conn, user_id)
    return found is not None and found.confirmed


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
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.NotAllowedError("not allowed")
    digest = credentials.username_digest(user.username)
    await credentials.check_throttle(conn, digest, ip)
    if not await credentials.password_matches(conn, user_id, password):
        await credentials.record_failure(conn, digest, ip)
        return None
    challenge = passkeys.new_challenge()
    await repo.set_registration_challenge(
        conn, user_id, challenge, common.CHALLENGE_LIFETIME
    )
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
        raise errors.InvalidInputError("start adding the passkey again")
    try:
        verified = passkeys.verify_registration(rp, response, challenge)
    except passkeys.InvalidPasskeyError:
        raise errors.InvalidInputError("the passkey could not be verified") from None
    async with common.conflicts_as_errors(conn):
        await repo.insert_passkey(
            conn,
            user_id,
            clean_name,
            verified.credential_id,
            verified.public_key,
            verified.sign_count,
        )
    await common.audit(conn, "identity.passkey_added", user_id, "user", user_id)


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
    user = await accounts_repo.get_user(conn, user_id)
    if user is None:
        raise errors.NotAllowedError("not allowed")
    digest = credentials.username_digest(user.username)
    await credentials.check_throttle(conn, digest, ip)
    if not await repo.passkey_belongs_to(conn, user_id, passkey_id):
        # The same answer for someone else's passkey and for none at all.
        raise errors.InvalidInputError("passkey does not exist")
    if not await credentials.password_matches(conn, user_id, password):
        await credentials.record_failure(conn, digest, ip)
        return False
    await repo.delete_passkey(conn, user_id, passkey_id)
    await common.audit(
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
        raise errors.InvalidInputError(
            f"name the passkey with 1-{MAX_PASSKEY_NAME} characters"
        )
    return clean


async def second_factor(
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
