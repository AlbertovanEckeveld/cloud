import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.core.migrations import (
    LOCK_KEY,
    SCHEMA_VERSION,
    MigrationError,
    check_schema_version,
    discover,
    main,
    migrate,
)

type Conn = AsyncConnection[TupleRow]


@pytest_asyncio.fixture
async def conn(test_database_url: Secret) -> AsyncIterator[Conn]:
    """A connection whose search_path points at a fresh, empty schema.

    The runner really commits, so each test gets its own schema instead of a
    rolled-back transaction; the schema is dropped afterwards.
    """
    schema = sql.Identifier(f"migrations_test_{uuid.uuid4().hex}")
    url = test_database_url.reveal()
    async with await AsyncConnection.connect(url, autocommit=True) as connection:
        await connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        await connection.execute(sql.SQL("SET search_path TO {}").format(schema))
        try:
            yield connection
        finally:
            await connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def write(directory: Path, name: str, sql: str) -> None:
    (directory / name).write_text(sql)


async def applied_ids(conn: Conn) -> list[int]:
    cursor = await conn.execute("SELECT id FROM schema_migrations ORDER BY id")
    return [row[0] for row in await cursor.fetchall()]


async def table_exists(conn: Conn, name: str) -> bool:
    cursor = await conn.execute("SELECT to_regclass(%s) IS NOT NULL", [name])
    row = await cursor.fetchone()
    return row is not None and bool(row[0])


# --- discover: reading the migrations directory ---------------------------


def test_discover_orders_by_version(tmp_path: Path) -> None:
    write(tmp_path, "002_second.sql", "SELECT 2")
    write(tmp_path, "001_first.sql", "SELECT 1")

    assert [m.name for m in discover(tmp_path)] == ["001_first", "002_second"]


def test_discover_records_a_sha256_checksum(tmp_path: Path) -> None:
    write(tmp_path, "001_first.sql", "SELECT 1")

    expected = hashlib.sha256(b"SELECT 1").hexdigest()
    assert discover(tmp_path)[0].checksum == expected


@pytest.mark.parametrize(
    "name",
    ["1_first.sql", "001-first.sql", "001_First.sql", "001_first.txt", "README.md"],
)
def test_discover_rejects_unexpected_files(tmp_path: Path, name: str) -> None:
    write(tmp_path, name, "SELECT 1")

    with pytest.raises(MigrationError, match="unexpected file"):
        discover(tmp_path)


def test_discover_rejects_duplicate_versions(tmp_path: Path) -> None:
    write(tmp_path, "001_first.sql", "SELECT 1")
    write(tmp_path, "001_other.sql", "SELECT 1")

    with pytest.raises(MigrationError, match="001"):
        discover(tmp_path)


def test_discover_rejects_a_gap_in_versions(tmp_path: Path) -> None:
    # A gap usually means a lost or misnumbered file after a merge.
    write(tmp_path, "001_first.sql", "SELECT 1")
    write(tmp_path, "003_third.sql", "SELECT 3")

    with pytest.raises(MigrationError, match="002"):
        discover(tmp_path)


def test_discover_rejects_symlinks(tmp_path: Path) -> None:
    # Never follow a link out of the migrations directory.
    outside = tmp_path / "outside.sql"
    outside.write_text("SELECT 1")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_first.sql").symlink_to(outside)

    with pytest.raises(MigrationError, match="unexpected file"):
        discover(migrations)


def test_discover_rejects_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(MigrationError, match="not a directory"):
        discover(tmp_path / "missing")


# --- migrate: applying migrations -----------------------------------------


@pytest.mark.asyncio
async def test_applies_pending_migrations_in_order(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x int);")
    write(tmp_path, "002_insert.sql", "INSERT INTO notes_probe VALUES (1);")

    applied = await migrate(conn, discover(tmp_path))

    assert [m.name for m in applied] == ["001_create", "002_insert"]
    assert await applied_ids(conn) == [1, 2]


@pytest.mark.asyncio
async def test_a_second_run_applies_nothing(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x int);")
    await migrate(conn, discover(tmp_path))

    assert await migrate(conn, discover(tmp_path)) == []


@pytest.mark.asyncio
async def test_applies_only_new_migrations(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x int);")
    await migrate(conn, discover(tmp_path))
    write(tmp_path, "002_insert.sql", "INSERT INTO notes_probe VALUES (1);")

    applied = await migrate(conn, discover(tmp_path))

    assert [m.name for m in applied] == ["002_insert"]


@pytest.mark.asyncio
async def test_a_failing_migration_leaves_nothing_behind(
    conn: Conn, tmp_path: Path
) -> None:
    write(tmp_path, "001_ok.sql", "CREATE TABLE first_probe (x int);")
    write(tmp_path, "002_fails.sql", "CREATE TABLE half_probe (x int); SELECT 1/0;")

    with pytest.raises(psycopg.errors.DivisionByZero):
        await migrate(conn, discover(tmp_path))

    assert await applied_ids(conn) == [1]
    assert await table_exists(conn, "first_probe")
    assert not await table_exists(conn, "half_probe")


@pytest.mark.asyncio
async def test_refuses_a_changed_applied_migration(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x int);")
    await migrate(conn, discover(tmp_path))
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x bigint);")
    write(tmp_path, "002_insert.sql", "INSERT INTO notes_probe VALUES (1);")

    with pytest.raises(MigrationError, match="001_create was changed"):
        await migrate(conn, discover(tmp_path))

    assert await applied_ids(conn) == [1]


@pytest.mark.asyncio
async def test_refuses_when_an_applied_migration_is_gone(
    conn: Conn, tmp_path: Path
) -> None:
    write(tmp_path, "001_create.sql", "CREATE TABLE notes_probe (x int);")
    write(tmp_path, "002_insert.sql", "INSERT INTO notes_probe VALUES (1);")
    await migrate(conn, discover(tmp_path))
    (tmp_path / "002_insert.sql").unlink()

    with pytest.raises(MigrationError, match="002"):
        await migrate(conn, discover(tmp_path))


@pytest.mark.asyncio
async def test_refuses_a_connection_without_autocommit(
    test_database_url: Secret, tmp_path: Path
) -> None:
    # Without autocommit, every migration would share one implicit transaction.
    url = test_database_url.reveal()
    async with await AsyncConnection.connect(url) as plain:
        with pytest.raises(MigrationError, match="autocommit"):
            await migrate(plain, discover(tmp_path))


@pytest.mark.asyncio
async def test_waits_while_another_run_holds_the_lock(
    conn: Conn, test_database_url: Secret, tmp_path: Path
) -> None:
    url = test_database_url.reveal()
    async with await AsyncConnection.connect(url, autocommit=True) as other:
        await other.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(migrate(conn, discover(tmp_path)), timeout=0.5)


@pytest.mark.asyncio
async def test_releases_the_lock_after_a_failure(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_fails.sql", "SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        await migrate(conn, discover(tmp_path))

    cursor = await conn.execute(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = %s",
        [LOCK_KEY],
    )
    assert await cursor.fetchone() == (0,)


# --- main: the `make migrate` entry point ---------------------------------


def test_main_reports_errors_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"DATABASE_URL": "postgresql://u:s3cr3t-pw@db.invalid/app"}

    assert main(tmp_path / "missing", env) == 1

    output = capsys.readouterr()
    assert "not a directory" in output.err
    assert "s3cr3t-pw" not in output.err + output.out


def test_main_reports_invalid_config(tmp_path: Path) -> None:
    assert main(tmp_path, {}) == 1


def test_main_applies_migrations_and_reports_them(
    test_database_url: Secret, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # main opens its own connection, so the schema is chosen via libpq's
    # `options` in the URL; public belongs to the session's migrated database.
    name = f"migrations_test_{uuid.uuid4().hex}"
    url = test_database_url.reveal()
    separator = "&" if "?" in url else "?"
    env = {"DATABASE_URL": f"{url}{separator}options=-csearch_path%3D{name}"}
    write(tmp_path, "001_create.sql", "CREATE TABLE main_probe (x int);")
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            assert main(tmp_path, env) == 0
            assert main(tmp_path, env) == 0
            cursor = admin.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = %s", [name]
            )
            assert cursor.fetchone() == (2,)  # main_probe and schema_migrations
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name))
            )

    output = capsys.readouterr().out
    assert output.count("applied 001_create") == 1
    assert "up to date (1 migrations)" in output


# --- the version the app was written for ------------------------------------------


def test_the_schema_version_is_the_newest_migration() -> None:
    # A new migration without raising SCHEMA_VERSION fails here, not in production.
    newest = discover(Path(__file__).parents[2] / "migrations")[-1]

    assert newest.version == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_a_database_at_the_version_passes(conn: Conn, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int)")
    write(tmp_path, "002_b.sql", "CREATE TABLE b (id int)")
    await migrate(conn, discover(tmp_path))

    await check_schema_version(conn, 2)


@pytest.mark.parametrize("expected", [3, 1])
@pytest.mark.asyncio
async def test_a_database_at_another_version_is_refused(
    conn: Conn, tmp_path: Path, expected: int
) -> None:
    # Behind: run make migrate. Ahead: older code on a newer schema, which
    # may no longer match what it checks; refused as well.
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int)")
    write(tmp_path, "002_b.sql", "CREATE TABLE b (id int)")
    await migrate(conn, discover(tmp_path))

    with pytest.raises(MigrationError, match="make migrate"):
        await check_schema_version(conn, expected)


@pytest.mark.asyncio
async def test_a_database_never_migrated_is_refused(conn: Conn) -> None:
    with pytest.raises(MigrationError, match="make migrate"):
        await check_schema_version(conn, 1)
