"""Managing passkeys: removing one, and passkeys counting as a second factor."""

import ipaddress
import uuid

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.mfa import passkeys
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.models import User
from identity_support import seed_user
from webauthn_support import SoftAuthenticator

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")
RP = passkeys.relying_party("http://localhost:8000")


async def with_password(conn: Conn, name: str, *, admin: bool = False) -> User:
    user = await seed_user(conn, name, platform_admin=admin)
    await accounts_repo.set_password_hash(
        conn, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # HTTP tests commit rows here; these tests count them (rolled back after).
    await db.execute("DELETE FROM login_failures")
    return await with_password(db, "alice")


async def add_passkey(conn: Conn, user: User, name: str = "Laptop") -> uuid.UUID:
    options = await mfa_service.begin_passkey(conn, RP, user.id, PASSWORD, ip=IP)
    assert options is not None
    device = SoftAuthenticator(origin=RP.origin)
    await mfa_service.finish_passkey(conn, RP, user.id, name, device.register(options))
    found = await mfa_service.list_passkeys(conn, user.id)
    return next(p.id for p in found if p.name == name)


async def remove(
    conn: Conn, user: User, passkey_id: uuid.UUID, password: str = PASSWORD
) -> bool:
    return await mfa_service.remove_passkey(conn, user.id, passkey_id, password, ip=IP)


async def names(conn: Conn, user: User) -> list[str]:
    return [p.name for p in await mfa_service.list_passkeys(conn, user.id)]


# --- removing -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_passkey_can_be_removed_with_the_password(
    db: Conn, alice: User
) -> None:
    laptop = await add_passkey(db, alice, "Laptop")
    await add_passkey(db, alice, "Telefoon")

    assert await remove(db, alice, laptop)

    assert await names(db, alice) == ["Telefoon"]
    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.passkey_removed'"
    )
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_removing_needs_the_password(db: Conn, alice: User) -> None:
    # A stolen session alone must not remove the user's passkeys.
    laptop = await add_passkey(db, alice)

    assert not await remove(db, alice, laptop, "wrong password!")

    assert await names(db, alice) == ["Laptop"]
    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_guessing_the_password_to_remove_is_throttled(
    db: Conn, alice: User
) -> None:
    laptop = await add_passkey(db, alice)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await remove(db, alice, laptop, "wrong password!")

    with pytest.raises(errors.TooManyAttemptsError):
        await remove(db, alice, laptop)


@pytest.mark.asyncio
async def test_nobody_can_remove_someone_elses_passkey(db: Conn, alice: User) -> None:
    laptop = await add_passkey(db, alice)
    mallory = await with_password(db, "mallory")

    with pytest.raises(errors.InvalidInputError):
        await remove(db, mallory, laptop)

    assert await names(db, alice) == ["Laptop"]


@pytest.mark.asyncio
async def test_removing_an_unknown_passkey_is_refused(db: Conn, alice: User) -> None:
    with pytest.raises(errors.InvalidInputError):
        await remove(db, alice, uuid.uuid7())


# --- a passkey counts as a second factor --------------------------------------


@pytest.mark.asyncio
async def test_without_totp_or_passkey_there_is_no_second_factor(
    db: Conn, alice: User
) -> None:
    assert await mfa_service.has_mfa(db, alice.id) is False


@pytest.mark.asyncio
async def test_a_passkey_is_a_second_factor(db: Conn, alice: User) -> None:
    await add_passkey(db, alice)

    assert await mfa_service.has_mfa(db, alice.id) is True


@pytest.mark.asyncio
async def test_totp_is_a_second_factor(db: Conn, alice: User) -> None:
    await db.execute(
        "INSERT INTO totp_credentials (id, user_id, secret_ciphertext,"
        " confirmed_at, created_at, updated_at)"
        " VALUES (gen_random_uuid(), %s, %s, now(), now(), now())",
        [alice.id, b"x" * 60],
    )

    assert await mfa_service.has_mfa(db, alice.id) is True


# --- a reset also removes passkeys --------------------------------------------


@pytest.mark.asyncio
async def test_a_reset_removes_the_passkeys_too(db: Conn, alice: User) -> None:
    # A lost phone may be the passkey; a reset must leave nothing behind.
    await add_passkey(db, alice)
    await mfa_service.begin_passkey(db, RP, alice.id, PASSWORD, ip=IP)

    await mfa_service.reset_mfa(db, None, alice.id)

    assert await names(db, alice) == []
    cursor = await db.execute(
        "SELECT count(*) FROM passkey_registration_challenges WHERE user_id = %s",
        [alice.id],
    )
    assert await cursor.fetchone() == (0,)
    assert await mfa_service.has_mfa(db, alice.id) is False
