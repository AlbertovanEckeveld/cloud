"""Logging in with a second factor: password first, then the TOTP code."""

import ipaddress
import time
from datetime import timedelta

import pyotp
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.mfa import totp
from cloud.modules.identity.models import User
from config_support import random_mfa_key
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")


@pytest.fixture
def key() -> Secret:
    return random_mfa_key()


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # HTTP tests commit rows here; these tests count them (rolled back after).
    await db.execute("DELETE FROM login_failures")
    await db.execute("DELETE FROM login_challenges")
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def secret(db: Conn, key: Secret, alice: User) -> str:
    """Alice's active TOTP secret. Confirmed with the previous step's code,
    so the current code is still unused for the login tests."""
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    previous = pyotp.TOTP(enrollment.secret).at(time.time() - totp.STEP_SECONDS)
    await mfa_service.confirm_totp(db, key, alice.id, previous)
    return enrollment.secret


def code_now(secret: str) -> str:
    return pyotp.TOTP(secret).now()


def wrong_code(secret: str) -> str:
    return f"{(int(code_now(secret)) + 1) % 1_000_000:06d}"


async def password_step(
    conn: Conn, username: str = "alice"
) -> accounts_service.MfaChallenge:
    result = await accounts_service.login(
        conn, username, PASSWORD, ip=IP, user_agent="pytest"
    )
    assert isinstance(result, accounts_service.MfaChallenge)
    return result


async def code_step(
    conn: Conn, key: Secret, challenge: accounts_service.MfaChallenge, code: str
) -> accounts_service.LoginResult | None:
    return await accounts_service.complete_mfa(
        conn, key, challenge.challenge_token, code, ip=IP, user_agent="pytest"
    )


async def session_count(conn: Conn, user: User) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM sessions WHERE user_id = %s", [user.id]
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def audit_actions(conn: Conn) -> list[tuple[object, ...]]:
    # Only this transaction's events (see test_service.audit_actions).
    cursor = await conn.execute(
        "SELECT action, outcome, details FROM audit_events"
        " WHERE created_at = now() ORDER BY id"
    )
    return list(await cursor.fetchall())


@pytest.mark.asyncio
async def test_without_totp_the_password_is_enough(db: Conn, alice: User) -> None:
    result = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="pytest"
    )

    assert isinstance(result, accounts_service.LoginResult)


@pytest.mark.asyncio
async def test_with_totp_the_password_alone_gives_no_session(
    db: Conn, alice: User, secret: str
) -> None:
    challenge = await password_step(db)

    assert len(challenge.challenge_token) >= 43
    assert await session_count(db, alice) == 0
    # The challenge is no session: it must not log anyone in.
    assert await accounts_service.resolve_session(db, challenge.challenge_token) is None


@pytest.mark.asyncio
async def test_the_right_code_starts_the_session(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)

    result = await code_step(db, key, challenge, code_now(secret))

    assert result is not None
    assert result.user.id == alice.id
    found = await accounts_service.resolve_session(db, result.token)
    assert found is not None
    assert found.id == alice.id
    actions = await audit_actions(db)
    assert actions[-1] == ("identity.login", "success", {"mfa": "totp"})


@pytest.mark.asyncio
async def test_only_a_hash_of_the_challenge_is_stored(
    db: Conn, alice: User, secret: str
) -> None:
    challenge = await password_step(db)

    cursor = await db.execute(
        "SELECT count(*) FROM login_challenges WHERE token_hash::text LIKE %s",
        [f"%{challenge.challenge_token}%"],
    )
    assert await cursor.fetchone() == (0,)


@pytest.mark.asyncio
async def test_a_wrong_code_gives_no_session(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)

    assert await code_step(db, key, challenge, wrong_code(secret)) is None

    assert await session_count(db, alice) == 0
    assert ("identity.mfa_failed", "failure", {}) in await audit_actions(db)


@pytest.mark.asyncio
async def test_after_a_typo_the_same_challenge_still_works(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    await code_step(db, key, challenge, wrong_code(secret))

    assert await code_step(db, key, challenge, code_now(secret)) is not None


@pytest.mark.asyncio
async def test_a_used_code_cannot_be_used_again(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    # Replay: a code seen over the shoulder must not log in a second time.
    code = code_now(secret)
    assert await code_step(db, key, await password_step(db), code) is not None

    assert await code_step(db, key, await password_step(db), code) is None


@pytest.mark.asyncio
async def test_a_code_older_than_the_last_used_is_refused(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    assert await code_step(db, key, await password_step(db), code_now(secret))
    older = pyotp.TOTP(secret).at(time.time() - totp.STEP_SECONDS)

    assert await code_step(db, key, await password_step(db), older) is None


@pytest.mark.asyncio
async def test_a_challenge_works_only_once(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    await code_step(db, key, challenge, code_now(secret))
    next_code = pyotp.TOTP(secret).at(time.time() + totp.STEP_SECONDS)

    with pytest.raises(errors.ChallengeExpiredError):
        await code_step(db, key, challenge, next_code)


@pytest.mark.asyncio
async def test_an_expired_challenge_is_refused(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    await db.execute(
        "UPDATE login_challenges SET expires_at = now() - interval '1 second'"
    )

    with pytest.raises(errors.ChallengeExpiredError):
        await code_step(db, key, challenge, code_now(secret))


@pytest.mark.asyncio
async def test_challenges_expire_after_five_minutes(
    db: Conn, alice: User, secret: str
) -> None:
    await password_step(db)

    cursor = await db.execute("SELECT expires_at - created_at FROM login_challenges")
    assert await cursor.fetchone() == (common.CHALLENGE_LIFETIME,)


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "made-up", "x" * 5000])
async def test_an_unknown_challenge_is_refused(
    db: Conn, key: Secret, alice: User, secret: str, token: str
) -> None:
    with pytest.raises(errors.ChallengeExpiredError):
        await accounts_service.complete_mfa(
            db, key, token, code_now(secret), ip=IP, user_agent="pytest"
        )


@pytest.mark.asyncio
async def test_a_user_disabled_in_between_cannot_finish(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    await db.execute("UPDATE users SET status = 'disabled' WHERE id = %s", [alice.id])

    with pytest.raises(errors.ChallengeExpiredError):
        await code_step(db, key, challenge, code_now(secret))
    assert await session_count(db, alice) == 0


@pytest.mark.asyncio
async def test_wrong_codes_are_throttled_like_wrong_passwords(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await code_step(db, key, challenge, wrong_code(secret))

    with pytest.raises(errors.TooManyAttemptsError):
        await code_step(db, key, challenge, code_now(secret))


@pytest.mark.asyncio
async def test_the_password_again_does_not_reset_the_code_failures(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    # Otherwise someone with the password could guess codes forever by
    # entering the password again after every few wrong codes.
    challenge = await password_step(db)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME - 1):
        await code_step(db, key, challenge, wrong_code(secret))

    challenge = await password_step(db)
    await code_step(db, key, challenge, wrong_code(secret))

    with pytest.raises(errors.TooManyAttemptsError):
        await code_step(db, key, challenge, code_now(secret))


@pytest.mark.asyncio
async def test_a_full_login_resets_the_failures(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    challenge = await password_step(db)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME - 1):
        await code_step(db, key, challenge, wrong_code(secret))
    assert await code_step(db, key, challenge, code_now(secret)) is not None

    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (0,)


@pytest.mark.asyncio
async def test_old_challenges_are_purged(db: Conn, alice: User, secret: str) -> None:
    await password_step(db)
    await db.execute(
        "UPDATE login_challenges SET expires_at = now() - %s", [timedelta(days=1)]
    )

    await password_step(db)

    cursor = await db.execute("SELECT count(*) FROM login_challenges")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_mfa_removed_in_between_means_start_over(
    db: Conn, key: Secret, alice: User, secret: str
) -> None:
    # After an admin reset the old challenge must not still lead to a session.
    challenge = await password_step(db)
    await db.execute("DELETE FROM totp_credentials WHERE user_id = %s", [alice.id])

    with pytest.raises(errors.ChallengeExpiredError):
        await code_step(db, key, challenge, code_now(secret))
