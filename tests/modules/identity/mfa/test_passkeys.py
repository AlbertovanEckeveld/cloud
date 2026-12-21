"""Adding a passkey: options from the server, a response from the device."""

import ipaddress
import json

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
from webauthn_support import SoftAuthenticator, b64url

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
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


async def begin(conn: Conn, user: User, password: str = PASSWORD) -> str:
    options = await mfa_service.begin_passkey(conn, RP, user.id, password, ip=IP)
    assert options is not None
    return options


async def add(
    conn: Conn, user: User, device: SoftAuthenticator, name: str = "Laptop"
) -> None:
    options = await begin(conn, user)
    await mfa_service.finish_passkey(conn, RP, user.id, name, device.register(options))


async def count_passkeys(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM passkeys")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


def test_relying_party_follows_the_public_origin() -> None:
    rp = passkeys.relying_party("https://cloud.example.org:8443")

    assert rp.id == "cloud.example.org"
    assert rp.origin == "https://cloud.example.org:8443"


# --- the options --------------------------------------------------------------


@pytest.mark.asyncio
async def test_options_ask_for_a_verified_discoverable_passkey(
    db: Conn, alice: User
) -> None:
    options = json.loads(await begin(db, alice))

    assert options["rp"]["id"] == "localhost"
    assert options["user"]["name"] == "alice"
    assert options["user"]["id"] == b64url(alice.id.bytes)
    selection = options["authenticatorSelection"]
    # Discoverable: login without typing a username. Verified: the device
    # checks a fingerprint or PIN, so the passkey alone is two factors.
    assert selection["residentKey"] == "required"
    assert selection["userVerification"] == "required"
    # No attestation: we do not ask which brand of device someone has.
    assert options["attestation"] == "none"
    assert len(options["challenge"]) >= 43


@pytest.mark.asyncio
async def test_options_need_the_password(db: Conn, alice: User) -> None:
    # A stolen session alone must not be able to add its own passkey.
    # None, not an exception: the failure must be committed, not rolled back.
    assert await mfa_service.begin_passkey(db, RP, alice.id, "wrong pw!", ip=IP) is None

    cursor = await db.execute("SELECT count(*) FROM login_failures")
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_guessing_the_password_for_options_is_throttled(
    db: Conn, alice: User
) -> None:
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await mfa_service.begin_passkey(db, RP, alice.id, "wrong pw!", ip=IP)

    with pytest.raises(errors.TooManyAttemptsError):
        await mfa_service.begin_passkey(db, RP, alice.id, PASSWORD, ip=IP)


@pytest.mark.asyncio
async def test_options_exclude_passkeys_the_user_already_has(
    db: Conn, alice: User
) -> None:
    device = SoftAuthenticator(origin=ORIGIN)
    await add(db, alice, device)

    options = json.loads(await begin(db, alice))

    excluded = [c["id"] for c in options["excludeCredentials"]]
    assert excluded == [b64url(device.credential_id)]


# --- the response -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_valid_response_adds_the_passkey(db: Conn, alice: User) -> None:
    await add(db, alice, SoftAuthenticator(origin=ORIGIN), name="  Telefoon ")

    found = await mfa_service.list_passkeys(db, alice.id)
    assert [p.name for p in found] == ["Telefoon"]
    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now()"
        " AND action = 'identity.passkey_added'"
    )
    assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_finishing_without_options_is_refused(db: Conn, alice: User) -> None:
    device = SoftAuthenticator(origin=ORIGIN)
    options = await begin(db, alice)
    await db.execute("DELETE FROM passkey_registration_challenges")

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(
            db, RP, alice.id, "x", device.register(options)
        )


@pytest.mark.asyncio
async def test_options_work_only_once(db: Conn, alice: User) -> None:
    options = await begin(db, alice)
    await mfa_service.finish_passkey(
        db, RP, alice.id, "one", SoftAuthenticator(origin=ORIGIN).register(options)
    )

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(
            db, RP, alice.id, "two", SoftAuthenticator(origin=ORIGIN).register(options)
        )
    assert await count_passkeys(db) == 1


@pytest.mark.asyncio
async def test_expired_options_are_refused(db: Conn, alice: User) -> None:
    options = await begin(db, alice)
    await db.execute(
        "UPDATE passkey_registration_challenges"
        " SET expires_at = now() - interval '1 second'"
    )

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(
            db, RP, alice.id, "x", SoftAuthenticator(origin=ORIGIN).register(options)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "rp_id", "challenge"),
    [
        ("https://evil.example", None, None),  # a phishing site
        (None, "evil.example", None),
        (None, None, b"\x00" * 32),  # a response to other options
    ],
)
async def test_responses_for_another_site_or_request_are_refused(
    db: Conn,
    alice: User,
    origin: str | None,
    rp_id: str | None,
    challenge: bytes | None,
) -> None:
    options = await begin(db, alice)
    device = SoftAuthenticator(origin=ORIGIN)
    credential = device.register(
        options, origin=origin, rp_id=rp_id, challenge=challenge
    )

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(db, RP, alice.id, "x", credential)
    assert await count_passkeys(db) == 0


@pytest.mark.asyncio
async def test_a_passkey_without_user_verification_is_refused(
    db: Conn, alice: User
) -> None:
    # Without a fingerprint or PIN, the passkey would be one factor only.
    options = await begin(db, alice)
    device = SoftAuthenticator(origin=ORIGIN, user_verified=False)

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(
            db, RP, alice.id, "x", device.register(options)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credential",
    [
        "",
        "not json",
        "[]",
        "{}",
        json.dumps({"id": "x", "rawId": "x"}),
        "{" * 5000,
        "x" * 20_000,  # far beyond any real response: refused unparsed
    ],
)
async def test_malformed_responses_are_refused(
    db: Conn, alice: User, credential: str
) -> None:
    await begin(db, alice)

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(db, RP, alice.id, "x", credential)


@pytest.mark.asyncio
async def test_the_same_passkey_cannot_be_added_twice(db: Conn, alice: User) -> None:
    device = SoftAuthenticator(origin=ORIGIN)
    await add(db, alice, device)
    bob = await seed_user(db, "bob")
    await accounts_repo.set_password_hash(
        db, bob.id, await passwords.hash_password(PASSWORD)
    )

    with pytest.raises(errors.ConflictError):
        await add(db, bob, device)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", "x" * 51, "bad\x00name", "line\nbreak"])
async def test_a_bad_name_is_refused_before_the_options_are_used(
    db: Conn, alice: User, name: str
) -> None:
    options = await begin(db, alice)
    credential = SoftAuthenticator(origin=ORIGIN).register(options)

    with pytest.raises(errors.InvalidInputError):
        await mfa_service.finish_passkey(db, RP, alice.id, name, credential)

    # A typo in the name must not use up the options.
    await mfa_service.finish_passkey(db, RP, alice.id, "Laptop", credential)


@pytest.mark.asyncio
async def test_users_start_without_passkeys(db: Conn, alice: User) -> None:
    assert await mfa_service.list_passkeys(db, alice.id) == []
