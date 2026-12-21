"""Logging in with a passkey: no username, no password, no TOTP code."""

import ipaddress
import json

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.mfa import passkeys
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.models import User
from identity_support import seed_user
from webauthn_support import SoftAuthenticator

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.10")
ORIGIN = "http://localhost:8000"
RP = passkeys.relying_party(ORIGIN)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    # HTTP tests commit rows here; these tests count them (rolled back after).
    await db.execute("DELETE FROM login_failures")
    await db.execute("DELETE FROM passkeys")
    await db.execute("DELETE FROM passkey_login_challenges")
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


async def register(conn: Conn, user: User) -> SoftAuthenticator:
    device = SoftAuthenticator(origin=ORIGIN)
    options = await mfa_service.begin_passkey(conn, RP, user.id, PASSWORD, ip=IP)
    assert options is not None
    await mfa_service.finish_passkey(
        conn, RP, user.id, "Laptop", device.register(options)
    )
    return device


@pytest_asyncio.fixture
async def device(db: Conn, alice: User) -> SoftAuthenticator:
    return await register(db, alice)


async def log_in(
    conn: Conn,
    answer: str,
    token: str,
    previous_token: str | None = None,
) -> accounts_service.LoginResult | None:
    return await accounts_service.complete_passkey_login(
        conn,
        RP,
        token,
        answer,
        ip=IP,
        user_agent="pytest",
        previous_token=previous_token,
    )


async def start(conn: Conn) -> accounts_service.PasskeyLoginStart:
    return await accounts_service.begin_passkey_login(conn, RP)


async def failures(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM login_failures")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def audited(conn: Conn, action: str) -> list[tuple[object, ...]]:
    cursor = await conn.execute(
        "SELECT target_id, details FROM audit_events"
        " WHERE created_at = now() AND action = %s",
        [action],
    )
    return list(await cursor.fetchall())


# --- the options --------------------------------------------------------------


@pytest.mark.asyncio
async def test_options_name_no_user_and_require_verification(db: Conn) -> None:
    started = await start(db)

    options = json.loads(started.options)
    # No list of credentials: that would tell who has an account.
    assert options.get("allowCredentials", []) == []
    assert options["userVerification"] == "required"
    assert options["rpId"] == "localhost"
    assert len(started.token) >= 43


@pytest.mark.asyncio
async def test_only_a_hash_of_the_browser_token_is_stored(db: Conn) -> None:
    started = await start(db)

    cursor = await db.execute(
        "SELECT count(*) FROM passkey_login_challenges WHERE token_hash::text LIKE %s",
        [f"%{started.token}%"],
    )
    assert await cursor.fetchone() == (0,)


# --- logging in ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_passkey_logs_in(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)

    result = await log_in(
        db, device.authenticate(started.options, alice.id.bytes), started.token
    )

    assert result is not None
    assert result.user.id == alice.id
    assert await accounts_service.resolve_session(db, result.token) is not None
    assert await audited(db, "identity.login") == [(str(alice.id), {"mfa": "passkey"})]
    found = await mfa_service.list_passkeys(db, alice.id)
    assert found[0].last_used_at is not None


@pytest.mark.asyncio
async def test_a_passkey_login_needs_no_totp_code(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    # A verified passkey is two factors by itself: device and fingerprint/PIN.
    await db.execute(
        "INSERT INTO totp_credentials (id, user_id, secret_ciphertext,"
        " confirmed_at, created_at, updated_at)"
        " VALUES (gen_random_uuid(), %s, %s, now(), now(), now())",
        [alice.id, b"x" * 60],
    )
    started = await start(db)

    result = await log_in(
        db, device.authenticate(started.options, alice.id.bytes), started.token
    )

    assert isinstance(result, accounts_service.LoginResult)


@pytest.mark.asyncio
async def test_options_work_only_once(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)
    await log_in(
        db, device.authenticate(started.options, alice.id.bytes), started.token
    )

    with pytest.raises(errors.ChallengeExpiredError):
        await log_in(
            db, device.authenticate(started.options, alice.id.bytes), started.token
        )


@pytest.mark.asyncio
async def test_expired_options_are_refused(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)
    await db.execute(
        "UPDATE passkey_login_challenges SET expires_at = now() - interval '1 second'"
    )

    with pytest.raises(errors.ChallengeExpiredError):
        await log_in(
            db, device.authenticate(started.options, alice.id.bytes), started.token
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "made-up", "x" * 5000])
async def test_an_unknown_browser_token_is_refused(
    db: Conn, alice: User, device: SoftAuthenticator, token: str
) -> None:
    started = await start(db)

    with pytest.raises(errors.ChallengeExpiredError):
        await log_in(db, device.authenticate(started.options, alice.id.bytes), token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "rp_id", "challenge"),
    [
        ("https://evil.example", None, None),  # a phishing site
        (None, "evil.example", None),
        (None, None, b"\x00" * 32),  # an answer to other options
    ],
)
async def test_answers_for_another_site_or_request_fail(
    db: Conn,
    alice: User,
    device: SoftAuthenticator,
    origin: str | None,
    rp_id: str | None,
    challenge: bytes | None,
) -> None:
    started = await start(db)
    answer = device.authenticate(
        started.options, alice.id.bytes, origin=origin, rp_id=rp_id, challenge=challenge
    )

    assert await log_in(db, answer, started.token) is None
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_a_signature_from_another_key_fails(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)
    forger = ec.generate_private_key(ec.SECP256R1())
    answer = device.authenticate(started.options, alice.id.bytes, signing_key=forger)

    assert await log_in(db, answer, started.token) is None


@pytest.mark.asyncio
async def test_an_unknown_passkey_fails(db: Conn, alice: User) -> None:
    started = await start(db)
    stranger = SoftAuthenticator(origin=ORIGIN)

    answer = stranger.authenticate(started.options, alice.id.bytes)

    assert await log_in(db, answer, started.token) is None
    assert await failures(db) == 1


@pytest.mark.asyncio
async def test_a_passkey_claiming_another_user_fails(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    # The user handle must belong to the passkey: alice's key cannot log in bob.
    bob = await seed_user(db, "bob")
    started = await start(db)

    assert (
        await log_in(
            db, device.authenticate(started.options, bob.id.bytes), started.token
        )
        is None
    )


@pytest.mark.asyncio
async def test_a_passkey_without_user_verification_fails(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)
    device.user_verified = False

    assert (
        await log_in(
            db, device.authenticate(started.options, alice.id.bytes), started.token
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["", "not json", "{}", "[]", "x" * 20_000])
async def test_malformed_answers_fail(db: Conn, alice: User, answer: str) -> None:
    started = await start(db)

    assert await log_in(db, answer, started.token) is None


@pytest.mark.asyncio
async def test_a_counter_that_goes_back_means_a_clone(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    started = await start(db)
    assert await log_in(
        db, device.authenticate(started.options, alice.id.bytes), started.token
    )

    # A copy of the key still has the old counter value.
    device.sign_count -= 1
    started = await start(db)
    answer = device.authenticate(started.options, alice.id.bytes, count_up=False)

    assert await log_in(db, answer, started.token) is None
    assert await audited(db, "identity.passkey_clone_suspected") == [
        (str(alice.id), {})
    ]


@pytest.mark.asyncio
async def test_synced_passkeys_with_a_zero_counter_keep_working(
    db: Conn, alice: User
) -> None:
    # iCloud and Google passkeys always report 0: that is not a clone.
    device = await register(db, alice)
    for _ in range(2):
        started = await start(db)
        answer = device.authenticate(started.options, alice.id.bytes, count_up=False)
        assert await log_in(db, answer, started.token) is not None


@pytest.mark.asyncio
async def test_a_disabled_user_cannot_log_in(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    await db.execute("UPDATE users SET status = 'disabled' WHERE id = %s", [alice.id])
    started = await start(db)

    assert (
        await log_in(
            db, device.authenticate(started.options, alice.id.bytes), started.token
        )
        is None
    )


@pytest.mark.asyncio
async def test_failures_from_one_address_are_throttled(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_IP):
        started = await start(db)
        await log_in(db, "not json", started.token)

    started = await start(db)
    with pytest.raises(errors.TooManyAttemptsError):
        await log_in(
            db, device.authenticate(started.options, alice.id.bytes), started.token
        )


@pytest.mark.asyncio
async def test_login_revokes_the_session_cookie_from_before(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    # Fixation, as with the password login.
    started = await start(db)
    first = await log_in(
        db, device.authenticate(started.options, alice.id.bytes), started.token
    )
    assert first is not None

    started = await start(db)
    await log_in(
        db,
        device.authenticate(started.options, alice.id.bytes),
        started.token,
        previous_token=first.token,
    )

    assert await accounts_service.resolve_session(db, first.token) is None


@pytest.mark.asyncio
async def test_old_options_are_purged(db: Conn) -> None:
    await start(db)
    await db.execute(
        "UPDATE passkey_login_challenges SET expires_at = now() - interval '1 day'"
    )

    await start(db)

    cursor = await db.execute("SELECT count(*) FROM passkey_login_challenges")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_an_answer_without_a_user_handle_fails(
    db: Conn, alice: User, device: SoftAuthenticator
) -> None:
    # Without it we cannot check that the key belongs to the user.
    started = await start(db)

    assert (
        await log_in(db, device.authenticate(started.options, b""), started.token)
        is None
    )
