"""Platform admins managing accounts: list, disable/enable, password, MFA reset."""

import ipaddress
import uuid

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import Outcome
from cloud.modules.identity import errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.admin import service as admin_service
from cloud.modules.identity.models import Status, User
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "a brand new passphrase"
IP = ipaddress.ip_address("192.0.2.20")


async def with_password(conn: Conn, name: str, *, admin: bool = False) -> User:
    user = await seed_user(conn, name, platform_admin=admin)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    # HTTP tests commit rows here; these tests count them (rolled back after).
    await db.execute("DELETE FROM login_failures")
    return await with_password(db, "root", admin=True)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await with_password(db, "alice")


async def login(conn: Conn, name: str) -> str:
    result = await accounts_service.login(
        conn, name, PASSWORD, ip=IP, user_agent="test"
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


async def audit_count(conn: Conn, action: str, outcome: str = "success") -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now()"
        " AND action = %s AND outcome = %s",
        [action, outcome],
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def status_of(conn: Conn, user: User) -> Status:
    found = await accounts_repo.get_user(conn, user.id)
    assert found is not None
    return found.status


async def disable(
    conn: Conn, actor: User, target: User, password: str = PASSWORD
) -> bool:
    return await admin_service.set_user_status(
        conn, actor.id, target.id, Status.DISABLED, password, ip=IP
    )


# --- listing ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_lists_users_by_username(
    db: Conn, admin: User, alice: User
) -> None:
    found = await admin_service.list_users(db, admin.id)

    names = [u.username for u in found]
    assert "alice" in names and "root" in names
    assert names == sorted(names)


@pytest.mark.asyncio
async def test_a_member_cannot_list_users(db: Conn, alice: User) -> None:
    with pytest.raises(errors.NotAllowedError):
        await admin_service.list_users(db, alice.id)


@pytest.mark.asyncio
async def test_a_disabled_admin_cannot_list_users(db: Conn) -> None:
    ghost = await seed_user(db, "ghost", platform_admin=True, disabled=True)

    with pytest.raises(errors.NotAllowedError):
        await admin_service.list_users(db, ghost.id)


@pytest.mark.asyncio
async def test_an_admin_looks_up_one_user(db: Conn, admin: User, alice: User) -> None:
    assert await admin_service.user_for_admin(db, admin.id, alice.id) == alice


@pytest.mark.asyncio
async def test_looking_up_an_unknown_user_is_refused(db: Conn, admin: User) -> None:
    with pytest.raises(errors.InvalidInputError):
        await admin_service.user_for_admin(db, admin.id, uuid.uuid7())


@pytest.mark.asyncio
async def test_a_member_cannot_look_up_a_user(db: Conn, alice: User) -> None:
    bob = await seed_user(db, "bob")

    with pytest.raises(errors.NotAllowedError):
        await admin_service.user_for_admin(db, alice.id, bob.id)


# --- disabling and enabling ---------------------------------------------------


@pytest.mark.asyncio
async def test_disabling_blocks_login_and_ends_every_session(
    db: Conn, admin: User, alice: User
) -> None:
    token = await login(db, "alice")

    assert await disable(db, admin, alice)

    assert await status_of(db, alice) is Status.DISABLED
    assert await accounts_service.resolve_session(db, token) is None
    cursor = await db.execute(
        "SELECT count(*) FROM sessions WHERE user_id = %s AND revoked_at IS NULL",
        [alice.id],
    )
    assert await cursor.fetchone() == (0,)
    assert await accounts_service.verify_password(db, "alice", PASSWORD) is None
    assert await audit_count(db, "identity.user_disabled") == 1


@pytest.mark.asyncio
async def test_enabling_lets_the_user_log_in_again(
    db: Conn, admin: User, alice: User
) -> None:
    assert await disable(db, admin, alice)

    assert await admin_service.set_user_status(
        db, admin.id, alice.id, Status.ACTIVE, PASSWORD, ip=IP
    )

    assert await accounts_service.verify_password(db, "alice", PASSWORD) is not None
    assert await audit_count(db, "identity.user_enabled") == 1


@pytest.mark.asyncio
async def test_disabling_needs_the_admins_own_password(
    db: Conn, admin: User, alice: User
) -> None:
    # A stolen admin session alone must not lock family members out.
    assert not await disable(db, admin, alice, "wrong password!")

    assert await status_of(db, alice) is Status.ACTIVE
    assert await audit_count(db, "identity.user_disabled") == 0
    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_guessing_the_admin_password_is_throttled(
    db: Conn, admin: User, alice: User
) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert not await disable(db, admin, alice, "wrong password!")

    with pytest.raises(errors.TooManyAttemptsError):
        await disable(db, admin, alice)


@pytest.mark.asyncio
async def test_an_admin_cannot_disable_themselves(db: Conn, admin: User) -> None:
    # Otherwise one mistake (or one stolen session) locks the platform.
    with pytest.raises(errors.NotAllowedError):
        await disable(db, admin, admin)


@pytest.mark.asyncio
async def test_a_member_cannot_disable_anyone(db: Conn, alice: User) -> None:
    bob = await with_password(db, "bob")

    with pytest.raises(errors.NotAllowedError):
        await disable(db, alice, bob)

    assert await status_of(db, bob) is Status.ACTIVE


@pytest.mark.asyncio
async def test_disabling_an_unknown_user_is_refused(db: Conn, admin: User) -> None:
    with pytest.raises(errors.InvalidInputError):
        await admin_service.set_user_status(
            db, admin.id, uuid.uuid7(), Status.DISABLED, PASSWORD, ip=IP
        )


# --- setting a password ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_sets_a_password_with_their_own_password(
    db: Conn, admin: User, alice: User
) -> None:
    token = await login(db, "alice")

    assert await admin_service.admin_set_password(
        db, admin.id, alice.id, NEW_PASSWORD, PASSWORD, ip=IP
    )

    assert await accounts_service.verify_password(db, "alice", NEW_PASSWORD) is not None
    assert await accounts_service.resolve_session(db, token) is None


@pytest.mark.asyncio
async def test_setting_a_password_needs_the_admins_own_password(
    db: Conn, admin: User, alice: User
) -> None:
    assert not await admin_service.admin_set_password(
        db, admin.id, alice.id, NEW_PASSWORD, "wrong password!", ip=IP
    )

    assert await accounts_service.verify_password(db, "alice", PASSWORD) is not None


@pytest.mark.asyncio
async def test_a_member_cannot_set_a_password(db: Conn, alice: User) -> None:
    bob = await with_password(db, "bob")

    with pytest.raises(errors.NotAllowedError):
        await admin_service.admin_set_password(
            db, alice.id, bob.id, NEW_PASSWORD, PASSWORD, ip=IP
        )


@pytest.mark.asyncio
async def test_a_weak_new_password_is_refused(
    db: Conn, admin: User, alice: User
) -> None:
    with pytest.raises(errors.InvalidInputError):
        await admin_service.admin_set_password(
            db, admin.id, alice.id, "short", PASSWORD, ip=IP
        )


# --- resetting MFA ------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_resets_mfa_with_their_own_password(
    db: Conn, admin: User, alice: User
) -> None:
    assert await admin_service.admin_reset_mfa(db, admin.id, alice.id, PASSWORD, ip=IP)

    assert await audit_count(db, "identity.mfa_reset") == 1


@pytest.mark.asyncio
async def test_resetting_mfa_needs_the_admins_own_password(
    db: Conn, admin: User, alice: User
) -> None:
    assert not await admin_service.admin_reset_mfa(
        db, admin.id, alice.id, "wrong password!", ip=IP
    )

    assert await audit_count(db, "identity.mfa_reset") == 0


@pytest.mark.asyncio
async def test_an_admin_cannot_reset_their_own_mfa(db: Conn, admin: User) -> None:
    with pytest.raises(errors.NotAllowedError):
        await admin_service.admin_reset_mfa(db, admin.id, admin.id, PASSWORD, ip=IP)


# --- denied actions are audited ----------------------------------------------


@pytest.mark.asyncio
async def test_a_denied_action_is_recorded(db: Conn, alice: User) -> None:
    await admin_service.record_denied(
        db, alice.id, "identity.user_disabled", None, ip=IP
    )

    cursor = await db.execute(
        "SELECT actor_id, outcome, target_type, details FROM audit_events"
        " WHERE created_at = now() AND action = 'identity.admin_denied'"
    )
    assert await cursor.fetchone() == (
        alice.id,
        Outcome.DENIED.value,
        None,
        {"attempted": "identity.user_disabled"},
    )


@pytest.mark.asyncio
async def test_a_denied_action_names_its_target(db: Conn, alice: User) -> None:
    bob = await seed_user(db, "bob")

    await admin_service.record_denied(db, alice.id, "identity.mfa_reset", bob.id, ip=IP)

    cursor = await db.execute(
        "SELECT target_type, target_id FROM audit_events"
        " WHERE created_at = now() AND action = 'identity.admin_denied'"
    )
    assert await cursor.fetchone() == ("user", str(bob.id))
