"""The shared trigger functions from migrations/001 (see ADR-0002)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow

from cloud.core.config import Secret

type Conn = AsyncConnection[TupleRow]

SYNCED_TABLE = """
CREATE TABLE {table} (
    id uuid PRIMARY KEY,
    body text NOT NULL,
    revision bigint NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    deleted_at timestamptz
);
CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON {table}
    FOR EACH ROW EXECUTE FUNCTION set_sync_columns();
"""

SERVER_TABLE = """
CREATE TABLE {table} (
    id uuid PRIMARY KEY,
    body text NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON {table}
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
"""

LONG_AGO = datetime.fromisoformat("2000-01-01T00:00:00+00:00")


async def create(db: Conn, template: str) -> None:
    query = sql.SQL(template).format(table=sql.Identifier("probe"))
    await db.execute(query)


async def fetch(db: Conn, columns: str, row_id: uuid.UUID) -> tuple[object, ...]:
    query = sql.SQL("SELECT {} FROM probe WHERE id = %s").format(sql.SQL(columns))
    cursor = await db.execute(query, [row_id])
    row = await cursor.fetchone()
    assert row is not None
    return row


# --- synced tables: set_sync_columns --------------------------------------


@pytest.mark.asyncio
async def test_insert_ignores_client_supplied_revision_and_times(db: Conn) -> None:
    await create(db, SYNCED_TABLE)
    row_id = uuid.uuid7()

    await db.execute(
        "INSERT INTO probe (id, body, revision, created_at, updated_at)"
        " VALUES (%s, 'x', 999999, %s, %s)",
        [row_id, LONG_AGO, LONG_AGO],
    )

    revision, created_at, updated_at = await fetch(
        db, "revision, created_at, updated_at", row_id
    )
    assert revision != 999999
    assert created_at != LONG_AGO
    assert updated_at == created_at


@pytest.mark.asyncio
async def test_every_change_gets_a_higher_revision(db: Conn) -> None:
    await create(db, SYNCED_TABLE)
    row_id = uuid.uuid7()
    await db.execute(
        "INSERT INTO probe (id, body, revision, created_at, updated_at)"
        " VALUES (%s, 'x', 0, now(), now())",
        [row_id],
    )
    (inserted,) = await fetch(db, "revision", row_id)

    await db.execute("UPDATE probe SET body = 'y' WHERE id = %s", [row_id])
    (updated,) = await fetch(db, "revision", row_id)

    # A soft delete is an update too, so offline clients learn about it.
    await db.execute("UPDATE probe SET deleted_at = now() WHERE id = %s", [row_id])
    (deleted,) = await fetch(db, "revision", row_id)

    assert isinstance(inserted, int)
    assert isinstance(updated, int)
    assert isinstance(deleted, int)
    assert inserted < updated < deleted


@pytest.mark.asyncio
async def test_update_cannot_rewrite_history(db: Conn) -> None:
    await create(db, SYNCED_TABLE)
    row_id = uuid.uuid7()
    await db.execute(
        "INSERT INTO probe (id, body, revision, created_at, updated_at)"
        " VALUES (%s, 'x', 0, now(), now())",
        [row_id],
    )
    (revision,) = await fetch(db, "revision", row_id)

    await db.execute(
        "UPDATE probe SET revision = 1, created_at = %s, updated_at = %s WHERE id = %s",
        [LONG_AGO, LONG_AGO, row_id],
    )

    new_revision, created_at, updated_at = await fetch(
        db, "revision, created_at, updated_at", row_id
    )
    assert isinstance(revision, int)
    assert new_revision != 1
    assert created_at != LONG_AGO
    assert updated_at != LONG_AGO


@pytest.mark.asyncio
async def test_synced_id_cannot_change(db: Conn) -> None:
    await create(db, SYNCED_TABLE)
    row_id = uuid.uuid7()
    await db.execute(
        "INSERT INTO probe (id, body, revision, created_at, updated_at)"
        " VALUES (%s, 'x', 0, now(), now())",
        [row_id],
    )

    with pytest.raises(psycopg.errors.RaiseException, match="id is immutable"):
        await db.execute(
            "UPDATE probe SET id = %s WHERE id = %s", [uuid.uuid7(), row_id]
        )


# --- server-managed tables: set_timestamps --------------------------------


@pytest.mark.asyncio
async def test_server_table_timestamps_are_set_by_the_database(db: Conn) -> None:
    await create(db, SERVER_TABLE)
    row_id = uuid.uuid7()

    await db.execute(
        "INSERT INTO probe (id, body, created_at, updated_at) VALUES (%s, 'x', %s, %s)",
        [row_id, LONG_AGO, LONG_AGO],
    )
    await db.execute(
        "UPDATE probe SET created_at = %s, updated_at = %s WHERE id = %s",
        [LONG_AGO, LONG_AGO, row_id],
    )

    created_at, updated_at = await fetch(db, "created_at, updated_at", row_id)
    assert created_at != LONG_AGO
    assert updated_at != LONG_AGO


@pytest.mark.asyncio
async def test_server_id_cannot_change(db: Conn) -> None:
    await create(db, SERVER_TABLE)
    row_id = uuid.uuid7()
    await db.execute(
        "INSERT INTO probe (id, body, created_at, updated_at)"
        " VALUES (%s, 'x', now(), now())",
        [row_id],
    )

    with pytest.raises(psycopg.errors.RaiseException, match="id is immutable"):
        await db.execute(
            "UPDATE probe SET id = %s WHERE id = %s", [uuid.uuid7(), row_id]
        )


# --- commit order equals revision order -----------------------------------


@pytest_asyncio.fixture
async def committed_probe(migrated_database: Secret) -> AsyncIterator[sql.Identifier]:
    """A synced table outside any test transaction, for multi-connection tests."""
    name = f"probe_{uuid.uuid4().hex}"
    schema = sql.Identifier(name)
    table = sql.Identifier(name, "probe")
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        await admin.execute(sql.SQL(SYNCED_TABLE).format(table=table))
        try:
            yield table
        finally:
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.mark.asyncio
async def test_a_second_writer_waits_until_the_first_commits(
    migrated_database: Secret, committed_probe: sql.Identifier
) -> None:
    # Otherwise a later-committed lower revision could be missed by a client
    # that already synced past it.
    url = migrated_database.reveal()
    insert = sql.SQL(
        "INSERT INTO {} (id, body, revision, created_at, updated_at)"
        " VALUES (%s, 'x', 0, now(), now())"
    ).format(committed_probe)
    async with (
        await AsyncConnection.connect(url) as first,
        await AsyncConnection.connect(url) as second,
    ):
        await first.execute(insert, [uuid.uuid7()])

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(second.execute(insert, [uuid.uuid7()]), 0.5)

        await first.commit()
