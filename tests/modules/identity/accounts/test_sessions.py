import hashlib
import ipaddress

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import cleanup
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import User
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # The route tests commit real sessions; these tests count the table, so
    # start from an empty one (rolled back with the rest of the test).
    await db.execute("DELETE FROM sessions")
    admin = await seed_user(db, "root", platform_admin=True)
    user = await seed_user(db, "alice")
    await accounts_service.set_password(db, admin.id, user.id, PASSWORD)
    return user


async def login(conn: Conn, previous_token: str | None = None) -> str:
    result = await accounts_service.login(
        conn,
        "alice",
        PASSWORD,
        ip=IP,
        user_agent="pytest",
        previous_token=previous_token,
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


async def audit_rows(conn: Conn) -> list[tuple[object, ...]]:
    # Only this transaction's events (see test_service.audit_actions).
    cursor = await conn.execute(
        "SELECT action, outcome, actor_id, target_id, host(ip) FROM audit_events"
        " WHERE created_at = now() ORDER BY id"
    )
    return list(await cursor.fetchall())


# --- login ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_returns_a_long_random_token(db: Conn, alice: User) -> None:
    first = await login(db)
    second = await login(db)

    assert len(first) >= 43  # 32 random bytes, base64url
    assert first != second


@pytest.mark.asyncio
async def test_only_a_hash_of_the_token_is_stored(db: Conn, alice: User) -> None:
    token = await login(db)

    cursor = await db.execute("SELECT token_hash, ip, user_agent FROM sessions")
    rows = await cursor.fetchall()
    assert rows == [(hashlib.sha256(token.encode()).digest(), IP, "pytest")]
    cursor = await db.execute(
        "SELECT count(*) FROM sessions WHERE token_hash::text LIKE %s", [f"%{token}%"]
    )
    assert await cursor.fetchone() == (0,)


@pytest.mark.asyncio
async def test_login_is_audited_with_the_ip(db: Conn, alice: User) -> None:
    await login(db)

    assert (await audit_rows(db))[-1] == (
        "identity.login",
        "success",
        alice.id,
        str(alice.id),
        "192.0.2.10",
    )


@pytest.mark.asyncio
async def test_failed_login_of_a_known_user_names_the_user(
    db: Conn, alice: User
) -> None:
    assert (
        await accounts_service.login(
            db, "alice", "wrong password!", ip=IP, user_agent="x"
        )
        is None
    )

    assert (await audit_rows(db))[-1] == (
        "identity.login_failed",
        "failure",
        None,
        str(alice.id),
        "192.0.2.10",
    )


@pytest.mark.asyncio
async def test_failed_login_never_stores_an_unknown_username(
    db: Conn, alice: User
) -> None:
    # People type their password into the username field; never keep it.
    typed = "my secret password"

    assert (
        await accounts_service.login(db, typed, PASSWORD, ip=IP, user_agent="x") is None
    )

    row = (await audit_rows(db))[-1]
    assert row[0] == "identity.login_failed"
    assert row[3] is None
    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE details::text LIKE %s", [f"%{typed}%"]
    )
    assert await cursor.fetchone() == (0,)


@pytest.mark.asyncio
async def test_user_agent_is_truncated(db: Conn, alice: User) -> None:
    await accounts_service.login(db, "alice", PASSWORD, ip=None, user_agent="x" * 5000)

    cursor = await db.execute("SELECT length(user_agent) FROM sessions")
    assert await cursor.fetchone() == (200,)


@pytest.mark.asyncio
async def test_login_revokes_the_previous_session(db: Conn, alice: User) -> None:
    # Session fixation: a session id known before login must not survive it.
    old = await login(db)

    new = await login(db, previous_token=old)

    assert await accounts_service.resolve_session(db, old) is None
    assert await accounts_service.resolve_session(db, new) == alice


# --- resolve_session ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_valid_token_resolves_to_its_user(db: Conn, alice: User) -> None:
    assert await accounts_service.resolve_session(db, await login(db)) == alice


@pytest.mark.parametrize("token", ["", "not-a-real-token", "x" * 10_000])
@pytest.mark.asyncio
async def test_unknown_tokens_resolve_to_nobody(
    db: Conn, alice: User, token: str
) -> None:
    await login(db)

    assert await accounts_service.resolve_session(db, token) is None


@pytest.mark.asyncio
async def test_a_session_expires_after_24_hours_idle(db: Conn, alice: User) -> None:
    token = await login(db)
    await db.execute("UPDATE sessions SET last_seen_at = now() - interval '25 hours'")

    assert await accounts_service.resolve_session(db, token) is None


@pytest.mark.asyncio
async def test_a_session_ends_after_30_days_even_when_active(
    db: Conn, alice: User
) -> None:
    token = await login(db)
    await db.execute("UPDATE sessions SET expires_at = now() - interval '1 second'")

    assert await accounts_service.resolve_session(db, token) is None


@pytest.mark.asyncio
async def test_the_absolute_lifetime_is_30_days(db: Conn, alice: User) -> None:
    await login(db)

    cursor = await db.execute("SELECT expires_at - created_at FROM sessions")
    row = await cursor.fetchone()
    assert row is not None
    assert row[0].days == 30


@pytest.mark.asyncio
async def test_use_refreshes_last_seen_at_most_every_5_minutes(
    db: Conn, alice: User
) -> None:
    token = await login(db)
    await db.execute("UPDATE sessions SET last_seen_at = now() - interval '4 minutes'")
    await accounts_service.resolve_session(db, token)
    cursor = await db.execute(
        "SELECT now() - last_seen_at > interval '3 minutes' FROM sessions"
    )
    assert await cursor.fetchone() == (True,)  # not refreshed yet: saves a write

    await db.execute("UPDATE sessions SET last_seen_at = now() - interval '6 minutes'")
    await accounts_service.resolve_session(db, token)
    cursor = await db.execute(
        "SELECT now() - last_seen_at < interval '1 minute' FROM sessions"
    )
    assert await cursor.fetchone() == (True,)


@pytest.mark.asyncio
async def test_a_disabled_user_loses_their_sessions(db: Conn, alice: User) -> None:
    token = await login(db)
    await db.execute("UPDATE users SET status = 'disabled' WHERE id = %s", [alice.id])

    assert await accounts_service.resolve_session(db, token) is None


# --- logout and revocation --------------------------------------------------


@pytest.mark.asyncio
async def test_logout_revokes_the_session(db: Conn, alice: User) -> None:
    token = await login(db)

    await accounts_service.logout(db, token)

    assert await accounts_service.resolve_session(db, token) is None
    assert (await audit_rows(db))[-1][:3] == ("identity.logout", "success", alice.id)


@pytest.mark.parametrize("token", ["unknown", "", "x" * 10_000])
@pytest.mark.asyncio
async def test_logout_with_an_unknown_token_does_nothing(
    db: Conn, alice: User, token: str
) -> None:
    await accounts_service.logout(db, token)

    assert [row[0] for row in await audit_rows(db)][-1] != "identity.logout"


@pytest.mark.asyncio
async def test_admin_password_reset_ends_all_sessions(db: Conn, alice: User) -> None:
    first, second = await login(db), await login(db)
    admin = await seed_user(db, "root2", platform_admin=True)

    await accounts_service.set_password(
        db, admin.id, alice.id, "a brand new passphrase"
    )

    assert await accounts_service.resolve_session(db, first) is None
    assert await accounts_service.resolve_session(db, second) is None


@pytest.mark.asyncio
async def test_changing_your_password_ends_your_other_sessions(
    db: Conn, alice: User
) -> None:
    current, other = await login(db), await login(db)

    await accounts_service.change_password(
        db,
        alice.id,
        current=PASSWORD,
        new="a brand new passphrase",
        keep_session=current,
    )

    assert await accounts_service.resolve_session(db, current) == alice
    assert await accounts_service.resolve_session(db, other) is None


# --- the daily clean-up -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_daily_purge_removes_expired_and_revoked_sessions(
    db: Conn, alice: User
) -> None:
    live, expired, revoked = [await login(db) for _ in range(3)]
    await db.execute(
        "UPDATE sessions SET expires_at = now() WHERE token_hash = %s",
        [hashlib.sha256(expired.encode()).digest()],
    )
    await db.execute(
        "UPDATE sessions SET revoked_at = now() WHERE token_hash = %s",
        [hashlib.sha256(revoked.encode()).digest()],
    )

    await cleanup.purge_expired(db)

    cursor = await db.execute(
        "SELECT token_hash FROM sessions WHERE user_id = %s", [alice.id]
    )
    assert await cursor.fetchall() == [(hashlib.sha256(live.encode()).digest(),)]
