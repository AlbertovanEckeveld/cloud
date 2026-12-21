"""Setting up TOTP: a secret is only active after one correct code."""

import time

import pyotp
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity import errors
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.mfa import totp
from cloud.modules.identity.models import User
from config_support import random_mfa_key
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]


@pytest.fixture
def key() -> Secret:
    return random_mfa_key()


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


def current_code(secret: str) -> str:
    return pyotp.TOTP(secret).now()


async def audit_actions(conn: Conn) -> list[tuple[object, ...]]:
    # Only this transaction's events (see test_service.audit_actions).
    cursor = await conn.execute(
        "SELECT action, actor_id, target_id FROM audit_events"
        " WHERE created_at = now() ORDER BY id"
    )
    return list(await cursor.fetchall())


@pytest.mark.asyncio
async def test_a_new_secret_is_not_active_yet(
    db: Conn, key: Secret, alice: User
) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)

    assert enrollment.uri.startswith("otpauth://totp/")
    assert enrollment.secret in enrollment.uri
    assert await mfa_service.has_totp(db, alice.id) is False


@pytest.mark.asyncio
async def test_the_secret_is_stored_encrypted(
    db: Conn, key: Secret, alice: User
) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)

    cursor = await db.execute(
        "SELECT secret_ciphertext FROM totp_credentials WHERE user_id = %s",
        [alice.id],
    )
    row = await cursor.fetchone()
    assert row is not None
    assert enrollment.secret.encode() not in row[0]
    assert totp.decrypt(key, alice.id, row[0]) == enrollment.secret


@pytest.mark.asyncio
async def test_a_correct_code_activates_it(db: Conn, key: Secret, alice: User) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)

    await mfa_service.confirm_totp(db, key, alice.id, current_code(enrollment.secret))

    assert await mfa_service.has_totp(db, alice.id) is True
    assert await audit_actions(db) == [
        ("identity.mfa_enabled", alice.id, str(alice.id)),
        ("identity.recovery_codes_created", alice.id, str(alice.id)),
    ]


@pytest.mark.asyncio
async def test_the_confirming_code_cannot_be_used_again(
    db: Conn, key: Secret, alice: User
) -> None:
    # Its time step is stored: a code seen over the shoulder during setup
    # must not work for a login a moment later.
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    code = current_code(enrollment.secret)

    await mfa_service.confirm_totp(db, key, alice.id, code)

    cursor = await db.execute(
        "SELECT last_used_step FROM totp_credentials WHERE user_id = %s", [alice.id]
    )
    row = await cursor.fetchone()
    now_step = int(time.time()) // totp.STEP_SECONDS
    # The code was made a moment ago: a step boundary may lie in between.
    assert row is not None
    assert row[0] in {now_step - 1, now_step}


@pytest.mark.asyncio
async def test_a_wrong_code_leaves_it_inactive(
    db: Conn, key: Secret, alice: User
) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    right = current_code(enrollment.secret)
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.confirm_totp(db, key, alice.id, wrong)

    assert await mfa_service.has_totp(db, alice.id) is False
    assert await audit_actions(db) == []


@pytest.mark.asyncio
async def test_confirming_without_starting_is_refused(
    db: Conn, key: Secret, alice: User
) -> None:
    with pytest.raises(errors.InvalidInputError):
        await mfa_service.confirm_totp(db, key, alice.id, "123456")


@pytest.mark.asyncio
async def test_starting_again_replaces_the_unconfirmed_secret(
    db: Conn, key: Secret, alice: User
) -> None:
    # A QR code someone glimpsed earlier stops working.
    first = await mfa_service.begin_totp(db, key, alice.id)
    second = await mfa_service.begin_totp(db, key, alice.id)

    assert first.secret != second.secret
    with pytest.raises(errors.InvalidInputError):
        await mfa_service.confirm_totp(db, key, alice.id, current_code(first.secret))
    await mfa_service.confirm_totp(db, key, alice.id, current_code(second.secret))


@pytest.mark.asyncio
async def test_an_active_secret_cannot_be_replaced(
    db: Conn, key: Secret, alice: User
) -> None:
    # Replacing it must go through disabling first (with checks), never by
    # simply starting over: that would let a stolen session swap the factor.
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    await mfa_service.confirm_totp(db, key, alice.id, current_code(enrollment.secret))

    with pytest.raises(errors.ConflictError):
        await mfa_service.begin_totp(db, key, alice.id)

    cursor = await db.execute(
        "SELECT secret_ciphertext FROM totp_credentials WHERE user_id = %s",
        [alice.id],
    )
    row = await cursor.fetchone()
    assert row is not None
    assert totp.decrypt(key, alice.id, row[0]) == enrollment.secret


@pytest.mark.asyncio
async def test_confirming_twice_is_refused(db: Conn, key: Secret, alice: User) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    await mfa_service.confirm_totp(db, key, alice.id, current_code(enrollment.secret))

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.confirm_totp(
            db, key, alice.id, current_code(enrollment.secret)
        )


@pytest.mark.asyncio
async def test_a_wrong_key_fails_closed(db: Conn, key: Secret, alice: User) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)

    with pytest.raises(totp.UnreadableSecretError):
        await mfa_service.confirm_totp(
            db, random_mfa_key(), alice.id, current_code(enrollment.secret)
        )
    assert await mfa_service.has_totp(db, alice.id) is False


@pytest.mark.asyncio
async def test_users_without_totp_have_none(db: Conn, alice: User) -> None:
    assert await mfa_service.has_totp(db, alice.id) is False


@pytest.mark.asyncio
async def test_the_pending_secret_can_be_shown_again(
    db: Conn, key: Secret, alice: User
) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)

    assert await mfa_service.pending_totp(db, key, alice.id) == enrollment


@pytest.mark.asyncio
async def test_an_active_secret_is_never_shown_again(
    db: Conn, key: Secret, alice: User
) -> None:
    enrollment = await mfa_service.begin_totp(db, key, alice.id)
    await mfa_service.confirm_totp(db, key, alice.id, current_code(enrollment.secret))

    assert await mfa_service.pending_totp(db, key, alice.id) is None


@pytest.mark.asyncio
async def test_no_pending_secret_without_setup(
    db: Conn, key: Secret, alice: User
) -> None:
    assert await mfa_service.pending_totp(db, key, alice.id) is None
