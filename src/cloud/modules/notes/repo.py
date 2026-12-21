"""SQL for notes; no rules.

Every query names the owner as well as the id, and skips deleted notes:
even a service bug cannot reach someone else's note (defense in depth).
"""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.notes.models import Note, NoteSummary

type Conn = AsyncConnection[TupleRow]


def _note(row: TupleRow) -> Note:
    return Note(
        id=row[0], title=row[1], body=row[2], revision=row[3], updated_at=row[4]
    )


async def insert_note(
    conn: Conn, note_id: uuid.UUID, owner_id: uuid.UUID, title: str, body: str
) -> Note:
    # revision and the timestamps come from the sync trigger.
    cursor = await conn.execute(
        "INSERT INTO notes (id, owner_id, title, body, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, now(), now())"
        " RETURNING id, title, body, revision, updated_at",
        [note_id, owner_id, title, body],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    return _note(row)


async def get_note(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> Note | None:
    cursor = await conn.execute(
        "SELECT id, title, body, revision, updated_at FROM notes"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL",
        [note_id, owner_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def list_notes(
    conn: Conn, owner_id: uuid.UUID, *, limit: int, offset: int
) -> list[NoteSummary]:
    # By revision: it rises with every change, also within one transaction.
    cursor = await conn.execute(
        "SELECT id, title, updated_at FROM notes"
        " WHERE owner_id = %s AND deleted_at IS NULL"
        " ORDER BY revision DESC LIMIT %s OFFSET %s",
        [owner_id, limit, offset],
    )
    return [
        NoteSummary(id=r[0], title=r[1], updated_at=r[2])
        for r in await cursor.fetchall()
    ]


async def update_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    base_revision: int,
    title: str,
    body: str,
) -> Note | None:
    """None when the note is missing, someone else's, deleted, or changed
    since `base_revision`: the service tells these apart."""
    cursor = await conn.execute(
        "UPDATE notes SET title = %s, body = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL AND revision = %s"
        " RETURNING id, title, body, revision, updated_at",
        [title, body, note_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def delete_note(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, base_revision: int
) -> bool:
    # A tombstone: the row stays for offline clients, the content goes.
    cursor = await conn.execute(
        "UPDATE notes SET title = '', body = '', deleted_at = now()"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL AND revision = %s",
        [note_id, owner_id, base_revision],
    )
    return cursor.rowcount == 1


async def search_notes(
    conn: Conn, owner_id: uuid.UUID, query: str, *, limit: int, offset: int
) -> list[NoteSummary]:
    # websearch_to_tsquery accepts anything a person types ("a b" -c) and
    # never fails on syntax; the query is a parameter like any other.
    cursor = await conn.execute(
        "SELECT id, title, updated_at"
        " FROM notes, websearch_to_tsquery('dutch', %s) AS query"
        " WHERE owner_id = %s AND deleted_at IS NULL AND search @@ query"
        " ORDER BY ts_rank(search, query) DESC, revision DESC"
        " LIMIT %s OFFSET %s",
        [query, owner_id, limit, offset],
    )
    return [
        NoteSummary(id=r[0], title=r[1], updated_at=r[2])
        for r in await cursor.fetchall()
    ]
