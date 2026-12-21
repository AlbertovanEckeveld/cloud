import asyncio
import uuid

import psycopg
import pytest
import pytest_asyncio
from argon2 import PasswordHasher
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.commands import bootstrap
from cloud.modules.identity.errors import InvalidInputError, NotAllowedError
from cloud.modules.identity.models import User
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

PASSWORD = "correct horse battery staple"


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    return await seed_user(db, "root", platform_admin=True)


@pytest_asyncio.fixture
async def alice(db: Conn, admin: User) -> User:
    user = await seed_user(db, "alice")
    await accounts_service.set_password(db, admin.id, user.id, PASSWORD)
    return user


async def stored_hash(conn: Conn, user_id: uuid.UUID) -> str | None:
    return await accounts_repo.get_password_hash(conn, user_id)


async def audit_actions(conn: Conn) -> list[str]:
    # Only this transaction's events: committed tests leave events behind,
    # and those can never be deleted. now() is the transaction's start time,
    # which the timestamps trigger also uses for created_at.
    cursor = await conn.execute(
        "SELECT action FROM audit_events WHERE created_at = now() ORDER BY id"
    )
    return [row[0] for row in await cursor.fetchall()]


# --- set_password (admin reset) ---------------------------------------------


@pytest.mark.asyncio
async def test_admin_sets_a_password_stored_only_as_argon2id(
    db: Conn, alice: User
) -> None:
    stored = await stored_hash(db, alice.id)

    assert stored is not None
    assert stored.startswith("$argon2id$")
    assert PASSWORD not in stored
    assert "identity.password_set" in await audit_actions(db)


@pytest.mark.asyncio
async def test_a_regular_user_cannot_set_someone_elses_password(
    db: Conn, alice: User
) -> None:
    bob = await seed_user(db, "bob")

    with pytest.raises(NotAllowedError):
        await accounts_service.set_password(db, alice.id, bob.id, PASSWORD)


@pytest.mark.asyncio
async def test_set_password_enforces_the_policy(db: Conn, admin: User) -> None:
    bob = await seed_user(db, "bob")

    with pytest.raises(InvalidInputError, match="too common"):
        await accounts_service.set_password(db, admin.id, bob.id, "password1234")


@pytest.mark.asyncio
async def test_set_password_for_an_unknown_user_is_invalid(
    db: Conn, admin: User
) -> None:
    with pytest.raises(InvalidInputError, match="user"):
        await accounts_service.set_password(db, admin.id, uuid.uuid7(), PASSWORD)


@pytest.mark.asyncio
async def test_audit_never_contains_the_password(db: Conn, alice: User) -> None:
    cursor = await db.execute("SELECT details::text FROM audit_events")
    everything = " ".join(row[0] for row in await cursor.fetchall())

    assert PASSWORD not in everything
    assert "argon2" not in everything


# --- verify_password (login) ------------------------------------------------


@pytest.mark.asyncio
async def test_correct_password_returns_the_user(db: Conn, alice: User) -> None:
    assert await accounts_service.verify_password(db, "alice", PASSWORD) == alice


@pytest.mark.asyncio
async def test_username_is_case_insensitive(db: Conn, alice: User) -> None:
    assert await accounts_service.verify_password(db, "Alice", PASSWORD) == alice


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("alice", PASSWORD + "!"),  # wrong password
        ("nobody", PASSWORD),  # unknown user
        ("root", PASSWORD),  # user without a password
        ("alice", "x" * 257),  # over the maximum length
    ],
)
@pytest.mark.asyncio
async def test_every_failure_looks_the_same(
    db: Conn, alice: User, username: str, password: str
) -> None:
    # Same result (None) whatever the reason: no way to learn which
    # usernames exist.
    assert await accounts_service.verify_password(db, username, password) is None


@pytest.mark.asyncio
async def test_a_disabled_user_cannot_log_in(db: Conn, alice: User) -> None:
    await db.execute("UPDATE users SET status = 'disabled' WHERE id = %s", [alice.id])

    assert await accounts_service.verify_password(db, "alice", PASSWORD) is None


@pytest.mark.asyncio
async def test_login_upgrades_a_hash_with_old_parameters(db: Conn, alice: User) -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    await accounts_repo.set_password_hash(db, alice.id, weak)

    assert await accounts_service.verify_password(db, "alice", PASSWORD) == alice

    upgraded = await stored_hash(db, alice.id)
    assert upgraded is not None
    assert upgraded != weak
    assert "m=65536" in upgraded


# --- change_password (by the user) ------------------------------------------


@pytest.mark.asyncio
async def test_user_changes_their_password(db: Conn, alice: User) -> None:
    new = "an even longer passphrase"

    await accounts_service.change_password(db, alice.id, current=PASSWORD, new=new)

    assert await accounts_service.verify_password(db, "alice", new) == alice
    assert await accounts_service.verify_password(db, "alice", PASSWORD) is None
    assert (await audit_actions(db))[-1] == "identity.password_changed"


@pytest.mark.asyncio
async def test_changing_requires_the_current_password(db: Conn, alice: User) -> None:
    with pytest.raises(NotAllowedError):
        await accounts_service.change_password(
            db, alice.id, current="wrong password here", new="an even longer passphrase"
        )


@pytest.mark.asyncio
async def test_change_enforces_the_policy(db: Conn, alice: User) -> None:
    with pytest.raises(InvalidInputError, match="12"):
        await accounts_service.change_password(
            db, alice.id, current=PASSWORD, new="short"
        )


@pytest.mark.asyncio
async def test_a_disabled_user_cannot_change_their_password(
    db: Conn, alice: User
) -> None:
    await db.execute("UPDATE users SET status = 'disabled' WHERE id = %s", [alice.id])

    with pytest.raises(NotAllowedError):
        await accounts_service.change_password(
            db, alice.id, current=PASSWORD, new="an even longer passphrase"
        )


# --- bootstrap_admin ----------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_creates_the_first_platform_admin(db: Conn) -> None:
    admin = await accounts_service.bootstrap_admin(
        db, username="root", display_name="Root", password=PASSWORD
    )

    assert admin.is_platform_admin
    assert await accounts_service.verify_password(db, "root", PASSWORD) == admin
    assert await audit_actions(db) == ["identity.admin_bootstrapped"]


@pytest.mark.asyncio
async def test_bootstrap_refuses_once_an_admin_exists(db: Conn, admin: User) -> None:
    with pytest.raises(NotAllowedError, match="already"):
        await accounts_service.bootstrap_admin(
            db, username="second", display_name="Second", password=PASSWORD
        )


@pytest.mark.asyncio
async def test_bootstrap_enforces_the_password_policy(db: Conn) -> None:
    with pytest.raises(InvalidInputError):
        await accounts_service.bootstrap_admin(
            db, username="root", display_name="Root", password="root"
        )


@pytest.mark.asyncio
async def test_concurrent_bootstraps_create_only_one_admin(
    migrated_database: Secret,
) -> None:
    url = migrated_database.reveal()
    async with (
        await AsyncConnection.connect(url) as first,
        await AsyncConnection.connect(url) as second,
    ):
        await first.execute("DELETE FROM users WHERE is_platform_admin")  # clean slate
        await first.commit()

        async def attempt(conn: Conn, name: str) -> bool:
            try:
                await accounts_service.bootstrap_admin(
                    conn, username=name, display_name=name, password=PASSWORD
                )
                await conn.commit()
                return True
            except NotAllowedError:
                await conn.rollback()
                return False

        results = await asyncio.gather(
            attempt(first, f"root{uuid.uuid4().hex[:6]}"),
            attempt(second, f"root{uuid.uuid4().hex[:6]}"),
        )

    assert sorted(results) == [False, True]


# --- the create-admin command -------------------------------------------------


def test_command_creates_an_admin_with_prompted_input(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = migrated_database.reveal()
    answers = iter(["cmdroot", "Command Root"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: PASSWORD)
    _remove_platform_admins(url)

    assert bootstrap.main({"DATABASE_URL": url}) == 0

    output = capsys.readouterr()
    assert "created platform admin cmdroot" in output.out
    assert PASSWORD not in output.out + output.err


def test_command_rejects_mismatched_password_confirmation(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(["cmdroot2", "Command Root"])
    typed = iter([PASSWORD, PASSWORD + "typo"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(typed))

    assert bootstrap.main({"DATABASE_URL": migrated_database.reveal()}) == 1
    assert "do not match" in capsys.readouterr().err


def test_command_reports_errors_in_one_line(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(["x", "Bad"])  # username too short
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: PASSWORD)
    _remove_platform_admins(migrated_database.reveal())

    assert bootstrap.main({"DATABASE_URL": migrated_database.reveal()}) == 1
    assert "create-admin: username" in capsys.readouterr().err


def test_command_reports_invalid_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert bootstrap.main({}) == 1
    assert "DATABASE_URL" in capsys.readouterr().err


def _remove_platform_admins(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DELETE FROM users WHERE is_platform_admin")
