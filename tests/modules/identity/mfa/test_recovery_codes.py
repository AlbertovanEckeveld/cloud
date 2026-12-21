"""Recovery codes: one-time codes for when the authenticator app is gone."""

import hashlib
import ipaddress
import re
import time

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
from cloud.modules.identity.mfa import recovery, totp
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.models import User
from config_support import random_mfa_key
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")
FORMAT = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){3}")


@pytest.fixture
def key() -> Secret:
    return random_mfa_key()


async def with_password(conn: Conn, name: str) -> User:
    user = await seed_user(conn, name)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


async def enable_totp(conn: Conn, key: Secret, user: User) -> list[str]:
    enrollment = await mfa_service.begin_totp(conn, key, user.id)
    previous = pyotp.TOTP(enrollment.secret).at(time.time() - totp.STEP_SECONDS)
    return await mfa_service.confirm_totp(conn, key, user.id, previous)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # HTTP tests commit rows here; these tests count them (rolled back after).
    await db.execute("DELETE FROM login_failures")
    return await with_password(db, "alice")


@pytest_asyncio.fixture
async def codes(db: Conn, key: Secret, alice: User) -> list[str]:
    return await enable_totp(db, key, alice)


async def log_in_with(
    conn: Conn, key: Secret, code: str, username: str = "alice"
) -> accounts_service.LoginResult | None:
    challenge = await accounts_service.login(
        conn, username, PASSWORD, ip=IP, user_agent="pytest"
    )
    assert isinstance(challenge, accounts_service.MfaChallenge)
    return await accounts_service.complete_mfa(
        conn, key, challenge.challenge_token, code, ip=IP, user_agent="pytest"
    )


# --- the codes themselves ----------------------------------------------------


def test_codes_are_ten_unique_codes_in_a_readable_format() -> None:
    codes = recovery.new_codes()

    assert len(codes) == recovery.CODE_COUNT == 10
    assert len(set(codes)) == 10
    for code in codes:
        assert FORMAT.fullmatch(code), code


def test_each_code_carries_80_bits() -> None:
    # 16 symbols from a 32-symbol alphabet: 16 * 5 = 80 bits, enough that a
    # plain SHA-256 suffices (nothing to brute-force from a leaked hash).
    assert len(recovery.ALPHABET) == 32
    assert len(recovery.new_codes()[0].replace("-", "")) == 16


@pytest.mark.parametrize(
    "typed", ["abcd-efgh-jkmn-pqrs", "ABCDEFGHJKMNPQRS", " abcd efgh jkmn pqrs "]
)
def test_case_dashes_and_spaces_do_not_matter(typed: str) -> None:
    assert recovery.digest(typed) == recovery.digest("ABCD-EFGH-JKMN-PQRS")


@pytest.mark.parametrize(
    "typed", ["", "ABCD-EFGH-JKMN-PQR", "ABCD-EFGH-JKMN-PQRSX", "ABCD-EFGH-JKMN-PQRU"]
)
def test_malformed_codes_have_no_digest(typed: str) -> None:
    # U is not in the alphabet; wrong lengths are no code at all.
    assert recovery.digest(typed) is None


# --- issuing them ------------------------------------------------------------


@pytest.mark.asyncio
async def test_turning_on_totp_issues_the_codes(
    db: Conn, alice: User, codes: list[str]
) -> None:
    assert len(codes) == 10
    assert await mfa_service.recovery_codes_left(db, alice.id) == 10


@pytest.mark.asyncio
async def test_only_hashes_are_stored(db: Conn, alice: User, codes: list[str]) -> None:
    cursor = await db.execute(
        "SELECT code_hash FROM recovery_codes WHERE user_id = %s", [alice.id]
    )
    stored = {row[0] for row in await cursor.fetchall()}

    expected = {hashlib.sha256(c.replace("-", "").encode()).digest() for c in codes}
    assert stored == expected


# --- logging in with one -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_recovery_code_replaces_the_totp_code(
    db: Conn, key: Secret, alice: User, codes: list[str]
) -> None:
    result = await log_in_with(db, key, codes[0].lower())

    assert result is not None
    assert result.user.id == alice.id
    assert await mfa_service.recovery_codes_left(db, alice.id) == 9
    cursor = await db.execute(
        "SELECT details FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.login'"
    )
    assert await cursor.fetchone() == ({"mfa": "recovery_code"},)


@pytest.mark.asyncio
async def test_a_recovery_code_works_only_once(
    db: Conn, key: Secret, alice: User, codes: list[str]
) -> None:
    assert await log_in_with(db, key, codes[0]) is not None

    assert await log_in_with(db, key, codes[0]) is None


@pytest.mark.asyncio
async def test_codes_of_another_user_do_not_work(
    db: Conn, key: Secret, alice: User, codes: list[str]
) -> None:
    bob = await with_password(db, "bob")
    await enable_totp(db, key, bob)

    assert await log_in_with(db, key, codes[0], username="bob") is None


@pytest.mark.asyncio
async def test_a_made_up_code_is_a_failed_login(
    db: Conn, key: Secret, alice: User, codes: list[str]
) -> None:
    assert await log_in_with(db, key, "ABCD-EFGH-JKMN-PQRS") is None

    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)


# --- new codes ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_codes_replace_the_old_ones(
    db: Conn, key: Secret, alice: User, codes: list[str]
) -> None:
    fresh = await mfa_service.regenerate_recovery_codes(db, alice.id, PASSWORD, ip=IP)

    assert fresh is not None
    assert len(fresh) == 10
    assert not set(fresh) & set(codes)
    assert await log_in_with(db, key, codes[1]) is None
    assert await log_in_with(db, key, fresh[0]) is not None


@pytest.mark.asyncio
async def test_new_codes_need_the_password(
    db: Conn, alice: User, codes: list[str]
) -> None:
    # A stolen session alone must not be able to issue codes for itself.
    # None, not an exception: the failure must be committed, not rolled back.
    refused = await mfa_service.regenerate_recovery_codes(
        db, alice.id, "not the password at all", ip=IP
    )

    assert refused is None

    assert await mfa_service.recovery_codes_left(db, alice.id) == 10
    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_guessing_the_password_for_new_codes_is_throttled(
    db: Conn, alice: User, codes: list[str]
) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert (
            await mfa_service.regenerate_recovery_codes(db, alice.id, "wrong!", ip=IP)
            is None
        )

    with pytest.raises(errors.TooManyAttemptsError):
        await mfa_service.regenerate_recovery_codes(db, alice.id, PASSWORD, ip=IP)


@pytest.mark.asyncio
async def test_new_codes_need_totp_turned_on(db: Conn, alice: User) -> None:
    with pytest.raises(errors.InvalidInputError):
        await mfa_service.regenerate_recovery_codes(db, alice.id, PASSWORD, ip=IP)


@pytest.mark.asyncio
async def test_new_codes_are_audited(db: Conn, alice: User, codes: list[str]) -> None:
    await mfa_service.regenerate_recovery_codes(db, alice.id, PASSWORD, ip=IP)

    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.recovery_codes_created'"
    )
    # Once when TOTP was turned on, once now.
    assert await cursor.fetchone() == (2,)
