"""Turning two-step verification off: by the user, or a reset by an admin."""

import ipaddress
import time
import uuid

import pyotp
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity import errors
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
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def setup(db: Conn, key: Secret, alice: User) -> tuple[str, list[str]]:
    """Alice's (TOTP secret, recovery codes); the current code is unused."""
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    previous = pyotp.TOTP(enrollment.secret).at(time.time() - totp.STEP_SECONDS)
    codes = await mfa_service.confirm_totp(db, key, alice.id, previous)
    return enrollment.secret, codes


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    return await seed_user(db, "root", platform_admin=True)


async def disable(
    conn: Conn, key: Secret, user: User, password: str, code: str
) -> bool:
    return await mfa_service.disable_totp(conn, key, user.id, password, code, ip=IP)


async def mfa_rows(conn: Conn, user: User) -> tuple[int, int]:
    cursor = await conn.execute(
        "SELECT (SELECT count(*) FROM totp_credentials WHERE user_id = %s),"
        " (SELECT count(*) FROM recovery_codes WHERE user_id = %s)",
        [user.id, user.id],
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


async def failures(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM login_failures")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def audited(conn: Conn, action: str) -> list[tuple[object, ...]]:
    cursor = await conn.execute(
        "SELECT actor_id, target_id FROM audit_events"
        " WHERE created_at = now() AND action = %s",
        [action],
    )
    return list(await cursor.fetchall())


# --- the user turns it off ---------------------------------------------------


@pytest.mark.asyncio
async def test_password_and_code_turn_it_off(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    secret, _ = setup

    assert await disable(db, key, alice, PASSWORD, pyotp.TOTP(secret).now())

    assert await mfa_service.has_totp(db, alice.id) is False
    assert await mfa_rows(db, alice) == (0, 0)
    assert await audited(db, "identity.mfa_disabled") == [(alice.id, str(alice.id))]


@pytest.mark.asyncio
async def test_a_recovery_code_also_works_to_turn_it_off(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    # The phone is lost but the user is still logged in somewhere.
    _, codes = setup

    assert await disable(db, key, alice, PASSWORD, codes[0])


@pytest.mark.asyncio
async def test_a_wrong_password_keeps_it_on(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    # A stolen session alone must not remove the second factor.
    secret, _ = setup

    assert not await disable(
        db, key, alice, "wrong password!", pyotp.TOTP(secret).now()
    )

    assert await mfa_service.has_totp(db, alice.id) is True
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_a_wrong_code_keeps_it_on(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    secret, _ = setup
    wrong = f"{(int(pyotp.TOTP(secret).now()) + 1) % 1_000_000:06d}"

    assert not await disable(db, key, alice, PASSWORD, wrong)

    assert await mfa_service.has_totp(db, alice.id) is True
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_guessing_to_turn_it_off_is_throttled(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    secret, _ = setup
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await disable(db, key, alice, "wrong password!", "000000")

    with pytest.raises(errors.TooManyAttemptsError):
        await disable(db, key, alice, PASSWORD, pyotp.TOTP(secret).now())


@pytest.mark.asyncio
async def test_turning_off_when_it_is_off_is_refused(
    db: Conn, key: Secret, alice: User
) -> None:
    with pytest.raises(errors.InvalidInputError):
        await disable(db, key, alice, PASSWORD, "000000")


@pytest.mark.asyncio
async def test_after_turning_off_the_password_is_enough_again(
    db: Conn, key: Secret, alice: User, setup: tuple[str, list[str]]
) -> None:
    secret, _ = setup
    await disable(db, key, alice, PASSWORD, pyotp.TOTP(secret).now())

    result = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="pytest"
    )

    assert isinstance(result, accounts_service.LoginResult)


# --- a reset by an admin, or by the server's operator ------------------------


@pytest.mark.asyncio
async def test_an_admin_can_reset_someone_elses_mfa(
    db: Conn, alice: User, admin: User, setup: tuple[str, list[str]]
) -> None:
    await mfa_service.reset_mfa(db, admin.id, alice.id)

    assert await mfa_rows(db, alice) == (0, 0)
    assert await audited(db, "identity.mfa_reset") == [(admin.id, str(alice.id))]


@pytest.mark.asyncio
async def test_a_reset_logs_the_user_out_everywhere(
    db: Conn, key: Secret, alice: User, admin: User, setup: tuple[str, list[str]]
) -> None:
    # Whoever had the lost phone may also have a session on it.
    secret, _ = setup
    challenge = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="pytest"
    )
    assert isinstance(challenge, accounts_service.MfaChallenge)
    session = await accounts_service.complete_mfa(
        db,
        key,
        challenge.challenge_token,
        pyotp.TOTP(secret).now(),
        ip=IP,
        user_agent="pytest",
    )
    assert session is not None

    await mfa_service.reset_mfa(db, admin.id, alice.id)

    assert await accounts_service.resolve_session(db, session.token) is None


@pytest.mark.asyncio
async def test_a_normal_user_cannot_reset_mfa(
    db: Conn, alice: User, setup: tuple[str, list[str]]
) -> None:
    mallory = await seed_user(db, "mallory")

    with pytest.raises(errors.NotAllowedError):
        await mfa_service.reset_mfa(db, mallory.id, alice.id)
    assert await mfa_rows(db, alice) == (1, 10)


@pytest.mark.asyncio
async def test_an_admin_cannot_reset_their_own_mfa(
    db: Conn, key: Secret, admin: User
) -> None:
    # Otherwise a stolen admin session could strip the admin's own factor.
    with pytest.raises(errors.NotAllowedError):
        await mfa_service.reset_mfa(db, admin.id, admin.id)


@pytest.mark.asyncio
async def test_the_operator_can_reset_anyone(
    db: Conn, admin: User, setup: tuple[str, list[str]], alice: User
) -> None:
    # actor None: the CLI on the server itself (make reset-mfa).
    await mfa_service.reset_mfa(db, None, alice.id)

    assert await mfa_rows(db, alice) == (0, 0)
    assert await audited(db, "identity.mfa_reset") == [(None, str(alice.id))]


@pytest.mark.asyncio
async def test_resetting_an_unknown_user_is_refused(db: Conn, admin: User) -> None:
    with pytest.raises(errors.InvalidInputError):
        await mfa_service.reset_mfa(db, admin.id, uuid.uuid7())
