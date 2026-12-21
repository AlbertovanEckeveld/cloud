"""Login throttling: failed attempts slow down further guessing."""

import hashlib
import ipaddress
from datetime import timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import User
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")
WRONG = "wrong password!!"
OTHER_IP = ipaddress.ip_address("198.51.100.7")


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # Other tests commit failures; start from an empty table (rolled back).
    await db.execute("DELETE FROM login_failures")
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


async def attempt(
    conn: Conn,
    username: str = "alice",
    password: str = WRONG,
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = IP,
) -> accounts_service.LoginResult | accounts_service.MfaChallenge | None:
    return await accounts_service.login(
        conn, username, password, ip=ip, user_agent="pytest"
    )


async def fail(conn: Conn, times: int, username: str = "alice") -> None:
    for _ in range(times):
        assert await attempt(conn, username=username) is None


async def age_failures(conn: Conn, by: timedelta) -> None:
    """Move every failure back in time, instead of sleeping in a test.

    The timestamps trigger keeps created_at fixed (as it should in the app),
    so it is switched off here; the test's rollback switches it on again.
    """
    await conn.execute("ALTER TABLE login_failures DISABLE TRIGGER timestamps")
    await conn.execute("UPDATE login_failures SET created_at = created_at - %s", [by])
    await conn.execute("ALTER TABLE login_failures ENABLE TRIGGER timestamps")


@pytest.mark.asyncio
async def test_a_few_failures_are_free(db: Conn, alice: User) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME - 1)

    assert await attempt(db, password=PASSWORD) is not None


@pytest.mark.asyncio
async def test_after_the_free_failures_even_the_right_password_must_wait(
    db: Conn, alice: User
) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)

    with pytest.raises(errors.TooManyAttemptsError) as raised:
        await attempt(db, password=PASSWORD)
    assert raised.value.retry_after >= 1


@pytest.mark.asyncio
async def test_after_waiting_the_user_may_try_again(db: Conn, alice: User) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)
    await age_failures(db, timedelta(seconds=2))

    assert await attempt(db, password=PASSWORD) is not None


@pytest.mark.asyncio
async def test_the_wait_doubles_with_each_failure(db: Conn, alice: User) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)
    waits = []
    for _ in range(3):
        with pytest.raises(errors.TooManyAttemptsError) as raised:
            await attempt(db)
        waits.append(raised.value.retry_after)
        await age_failures(db, timedelta(seconds=raised.value.retry_after))
        assert await attempt(db) is None  # allowed again, and fails again

    assert waits == [1, 2, 4]


@pytest.mark.asyncio
async def test_the_wait_is_capped(db: Conn, alice: User) -> None:
    digest = hashlib.sha256(b"alice").digest()
    for _ in range(40):
        await accounts_repo.insert_login_failure(db, digest, IP)

    with pytest.raises(errors.TooManyAttemptsError) as raised:
        await attempt(db)
    cap = credentials.MAX_THROTTLE_DELAY.total_seconds()
    assert cap - 5 <= raised.value.retry_after <= cap


@pytest.mark.asyncio
async def test_failures_older_than_the_window_do_not_count(
    db: Conn, alice: User
) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)
    await age_failures(db, credentials.THROTTLE_WINDOW + timedelta(seconds=1))

    await fail(db, credentials.FREE_FAILURES_PER_USERNAME - 1)
    assert await attempt(db, password=PASSWORD) is not None


@pytest.mark.asyncio
async def test_unknown_usernames_are_throttled_the_same(db: Conn, alice: User) -> None:
    # Otherwise the throttle itself would tell which usernames exist.
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME, username="nobody")

    with pytest.raises(errors.TooManyAttemptsError):
        await attempt(db, username="nobody")


@pytest.mark.asyncio
async def test_username_case_does_not_give_extra_attempts(
    db: Conn, alice: User
) -> None:
    for name in ["alice", "Alice", "ALICE", "aLiCe", "alicE"]:
        await attempt(db, username=name)

    with pytest.raises(errors.TooManyAttemptsError):
        await attempt(db, username="ALIce", password=PASSWORD)


@pytest.mark.asyncio
async def test_a_successful_login_resets_the_username_count(
    db: Conn, alice: User
) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME - 1)
    assert await attempt(db, password=PASSWORD) is not None

    await fail(db, credentials.FREE_FAILURES_PER_USERNAME - 1)
    assert await attempt(db, password=PASSWORD) is not None


@pytest.mark.asyncio
async def test_one_ip_guessing_many_usernames_is_throttled(
    db: Conn, alice: User
) -> None:
    # Password spraying: few tries per account, many accounts, one address.
    for n in range(credentials.FREE_FAILURES_PER_IP):
        await attempt(db, username=f"user{n}")

    with pytest.raises(errors.TooManyAttemptsError):
        await attempt(db, password=PASSWORD)
    assert await attempt(db, password=PASSWORD, ip=OTHER_IP) is not None


@pytest.mark.asyncio
async def test_a_throttled_username_is_throttled_from_every_ip(
    db: Conn, alice: User
) -> None:
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)

    with pytest.raises(errors.TooManyAttemptsError):
        await attempt(db, password=PASSWORD, ip=OTHER_IP)


@pytest.mark.asyncio
async def test_without_an_ip_only_the_username_counts(db: Conn, alice: User) -> None:
    for n in range(credentials.FREE_FAILURES_PER_IP):
        await attempt(db, username=f"user{n}", ip=None)

    assert await attempt(db, password=PASSWORD, ip=None) is not None


@pytest.mark.asyncio
async def test_a_throttled_attempt_is_not_recorded(db: Conn, alice: User) -> None:
    # Otherwise waiting would never help: each early try would add a failure.
    await fail(db, credentials.FREE_FAILURES_PER_USERNAME)
    for _ in range(5):
        with pytest.raises(errors.TooManyAttemptsError):
            await attempt(db)

    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (credentials.FREE_FAILURES_PER_USERNAME,)


@pytest.mark.asyncio
async def test_only_a_digest_of_the_username_is_stored(db: Conn, alice: User) -> None:
    typed = "my secret password typed in the wrong field"
    await attempt(db, username=typed)

    cursor = await db.execute("SELECT username_digest, ip FROM login_failures")
    assert await cursor.fetchall() == [(hashlib.sha256(typed.encode()).digest(), IP)]


@pytest.mark.asyncio
async def test_old_failures_are_purged(db: Conn, alice: User) -> None:
    await fail(db, 3)
    await age_failures(db, credentials.THROTTLE_WINDOW + timedelta(seconds=1))

    await attempt(db)

    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)
