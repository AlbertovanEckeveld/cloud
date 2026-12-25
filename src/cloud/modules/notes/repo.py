"""SQL for notes and their folders; no rules.

Every query names the owner as well as the id, and skips deleted rows:
even a service bug cannot reach someone else's note (defense in depth).
"""

import uuid
from datetime import timedelta
from enum import StrEnum

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.notes.models import (
    Attachment,
    Folder,
    Note,
    NoteSummary,
    NoteVersion,
    TagCount,
    Trashed,
    VersionSummary,
)

type Conn = AsyncConnection[TupleRow]


class Lock(StrEnum):
    NONE = "none"
    SHARE = "share"  # nobody may delete it meanwhile
    UPDATE = "update"  # nobody may change it meanwhile


# One complete query per lock: no SQL is ever put together from parts.
_GET_FOLDER = {
    Lock.NONE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL AND trashed_at IS NULL",
    Lock.SHARE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
    " AND trashed_at IS NULL FOR SHARE",
    Lock.UPDATE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
    " AND trashed_at IS NULL FOR UPDATE",
}
_ALL_FOLDERS = {
    Lock.NONE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE owner_id = %s AND deleted_at IS NULL"
    " AND trashed_at IS NULL ORDER BY lower(name), id",
    Lock.SHARE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE owner_id = %s AND deleted_at IS NULL"
    " AND trashed_at IS NULL ORDER BY lower(name), id"
    " FOR SHARE",
    Lock.UPDATE: "SELECT id, parent_id, name, revision FROM note_folders"
    " WHERE owner_id = %s AND deleted_at IS NULL"
    " AND trashed_at IS NULL ORDER BY lower(name), id"
    " FOR UPDATE",
}


def _note(row: TupleRow) -> Note:
    return Note(
        id=row[0],
        folder_id=row[1],
        title=row[2],
        body=row[3],
        revision=row[4],
        updated_at=row[5],
    )


def _summary(row: TupleRow) -> NoteSummary:
    return NoteSummary(
        id=row[0], folder_id=row[1], title=row[2], revision=row[3], updated_at=row[4]
    )


def _folder(row: TupleRow) -> Folder:
    return Folder(id=row[0], parent_id=row[1], name=row[2], revision=row[3])


# --- notes -----------------------------------------------------------------------


async def insert_note(
    conn: Conn,
    note_id: uuid.UUID,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    title: str,
    body: str,
) -> Note:
    # revision and the timestamps come from the sync trigger.
    cursor = await conn.execute(
        "INSERT INTO notes (id, owner_id, folder_id, title, body, created_at,"
        " updated_at) VALUES (%s, %s, %s, %s, %s, now(), now())"
        " RETURNING id, folder_id, title, body, revision, updated_at",
        [note_id, owner_id, folder_id, title, body],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    return _note(row)


async def get_note(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> Note | None:
    cursor = await conn.execute(
        "SELECT id, folder_id, title, body, revision, updated_at FROM notes"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL",
        [note_id, owner_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def get_note_for_update(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> Note | None:
    cursor = await conn.execute(
        "SELECT id, folder_id, title, body, revision, updated_at FROM notes"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL FOR UPDATE",
        [note_id, owner_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def set_body(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, body: str
) -> None:
    """Only after get_note_for_update in the same transaction: no revision
    check, as the row is locked since it was read."""
    await conn.execute(
        "UPDATE notes SET body = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL",
        [body, note_id, owner_id],
    )


async def count_notes(conn: Conn, owner_id: uuid.UUID) -> int:
    cursor = await conn.execute(
        # With the trash: what is in it counts too, until it is emptied.
        "SELECT count(*) FROM notes WHERE owner_id = %s AND deleted_at IS NULL",
        [owner_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def titles_in_folder(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID | None
) -> set[str]:
    """The live titles in one folder (None: the top), in lower case."""
    cursor = await conn.execute(
        "SELECT lower(title) FROM notes WHERE owner_id = %s"
        " AND folder_id IS NOT DISTINCT FROM %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL",
        [owner_id, folder_id],
    )
    return {r[0] for r in await cursor.fetchall()}


async def list_notes(
    conn: Conn, owner_id: uuid.UUID, *, limit: int, offset: int
) -> list[NoteSummary]:
    # By revision: it rises with every change, also within one transaction.
    cursor = await conn.execute(
        "SELECT id, folder_id, title, revision, updated_at FROM notes"
        " WHERE owner_id = %s AND deleted_at IS NULL AND trashed_at IS NULL"
        " ORDER BY revision DESC LIMIT %s OFFSET %s",
        [owner_id, limit, offset],
    )
    return [_summary(r) for r in await cursor.fetchall()]


async def all_notes(conn: Conn, owner_id: uuid.UUID) -> list[NoteSummary]:
    """Every live note, by title: for the tree."""
    cursor = await conn.execute(
        "SELECT id, folder_id, title, revision, updated_at FROM notes"
        " WHERE owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL ORDER BY lower(title), id",
        [owner_id],
    )
    return [_summary(r) for r in await cursor.fetchall()]


async def search_notes(
    conn: Conn, owner_id: uuid.UUID, query: str, *, limit: int, offset: int
) -> list[NoteSummary]:
    # websearch_to_tsquery accepts anything a person types ("a b" -c) and
    # never fails on syntax; the query is a parameter like any other.
    cursor = await conn.execute(
        "SELECT id, folder_id, title, revision, updated_at"
        " FROM notes, websearch_to_tsquery('dutch', %s) AS query"
        " WHERE owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND search @@ query"
        " ORDER BY ts_rank(search, query) DESC, revision DESC"
        " LIMIT %s OFFSET %s",
        [query, owner_id, limit, offset],
    )
    return [_summary(r) for r in await cursor.fetchall()]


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
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s"
        " RETURNING id, folder_id, title, body, revision, updated_at",
        [title, body, note_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def rename_note(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, base_revision: int, title: str
) -> Note | None:
    cursor = await conn.execute(
        "UPDATE notes SET title = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s"
        " RETURNING id, folder_id, title, body, revision, updated_at",
        [title, note_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def move_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    base_revision: int,
    folder_id: uuid.UUID | None,
) -> Note | None:
    cursor = await conn.execute(
        "UPDATE notes SET folder_id = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s"
        " RETURNING id, folder_id, title, body, revision, updated_at",
        [folder_id, note_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def trash_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    base_revision: int,
    batch: uuid.UUID,
) -> bool:
    """Into the trash, with its content (and its links, tags and favourite)."""
    cursor = await conn.execute(
        "UPDATE notes SET trashed_at = now(), trash_batch = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s",
        [batch, note_id, owner_id, base_revision],
    )
    return cursor.rowcount == 1


# --- the trash -------------------------------------------------------------------


async def trashed_notes(
    conn: Conn, owner_id: uuid.UUID, batch: uuid.UUID
) -> list[Note]:
    cursor = await conn.execute(
        "SELECT id, folder_id, title, body, revision, updated_at FROM notes"
        " WHERE owner_id = %s AND trash_batch = %s AND deleted_at IS NULL"
        " AND trashed_at IS NOT NULL FOR UPDATE",
        [owner_id, batch],
    )
    return [_note(r) for r in await cursor.fetchall()]


async def trashed_folders(
    conn: Conn, owner_id: uuid.UUID, batch: uuid.UUID
) -> list[Folder]:
    cursor = await conn.execute(
        "SELECT id, parent_id, name, revision FROM note_folders"
        " WHERE owner_id = %s AND trash_batch = %s AND deleted_at IS NULL"
        " AND trashed_at IS NOT NULL FOR UPDATE",
        [owner_id, batch],
    )
    return [_folder(r) for r in await cursor.fetchall()]


async def restore_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    title: str,
) -> Note | None:
    """Out of the trash, to this place under this title."""
    cursor = await conn.execute(
        "UPDATE notes SET trashed_at = NULL, trash_batch = NULL, folder_id = %s,"
        " title = %s WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NOT NULL"
        " RETURNING id, folder_id, title, body, revision, updated_at",
        [folder_id, title, note_id, owner_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _note(row)


async def restore_folder(
    conn: Conn,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    name: str,
) -> Folder | None:
    """Out of the trash, to this place under this name."""
    cursor = await conn.execute(
        "UPDATE note_folders SET trashed_at = NULL, trash_batch = NULL,"
        " parent_id = %s, name = %s WHERE id = %s AND owner_id = %s"
        " AND deleted_at IS NULL AND trashed_at IS NOT NULL"
        " RETURNING id, parent_id, name, revision",
        [parent_id, name, folder_id, owner_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _folder(row)


async def trash_items(conn: Conn, owner_id: uuid.UUID) -> list[Trashed]:
    """Everything of one's own in the trash, without text."""
    cursor = await conn.execute(
        "SELECT id, parent_id, name, trash_batch, trashed_at, true FROM note_folders"
        " WHERE owner_id = %s AND deleted_at IS NULL AND trashed_at IS NOT NULL"
        " UNION ALL"
        " SELECT id, folder_id, title, trash_batch, trashed_at, false FROM notes"
        " WHERE owner_id = %s AND deleted_at IS NULL AND trashed_at IS NOT NULL",
        [owner_id, owner_id],
    )
    return [Trashed(*row) for row in await cursor.fetchall()]


async def owners_with_trash(conn: Conn, older_than: timedelta) -> list[uuid.UUID]:
    """Whose trash holds something put in longer ago than `older_than`."""
    cursor = await conn.execute(
        "SELECT owner_id FROM notes WHERE deleted_at IS NULL"
        " AND trashed_at <= now() - %s"
        " UNION SELECT owner_id FROM note_folders WHERE deleted_at IS NULL"
        " AND trashed_at <= now() - %s",
        [older_than, older_than],
    )
    return [r[0] for r in await cursor.fetchall()]


async def purge_trash(conn: Conn, owner_id: uuid.UUID, older_than: timedelta) -> None:
    """Gone for good: what one put in the trash longer ago than `older_than`
    (zero: all of it) becomes a tombstone, for offline clients; its title,
    text, links and tags go, and a favourite becomes a tombstone too."""
    cursor = await conn.execute(
        "UPDATE notes SET title = '', body = '', deleted_at = now(),"
        " trashed_at = NULL, trash_batch = NULL"
        " WHERE owner_id = %s AND deleted_at IS NULL AND trashed_at <= now() - %s"
        " RETURNING id",
        [owner_id, older_than],
    )
    gone = [r[0] for r in await cursor.fetchall()]
    await conn.execute(
        "UPDATE note_folders SET name = '', deleted_at = now(),"
        " trashed_at = NULL, trash_batch = NULL"
        " WHERE owner_id = %s AND deleted_at IS NULL AND trashed_at <= now() - %s",
        [owner_id, older_than],
    )
    # Their versions keep the text the tombstone no longer has: gone too.
    await conn.execute(
        "DELETE FROM note_versions WHERE owner_id = %s AND note_id = ANY(%s)",
        [owner_id, gone],
    )
    # Their attachments too: tombstones, and so queued for removal (028).
    await conn.execute(
        "UPDATE note_attachments SET name = '', deleted_at = now()"
        " WHERE owner_id = %s AND note_id = ANY(%s) AND deleted_at IS NULL",
        [owner_id, gone],
    )
    await conn.execute(
        "DELETE FROM note_links WHERE owner_id = %s AND source_id = ANY(%s)",
        [owner_id, gone],
    )
    await conn.execute(
        "DELETE FROM note_tags WHERE owner_id = %s AND note_id = ANY(%s)",
        [owner_id, gone],
    )
    await conn.execute(
        "UPDATE note_favourites SET deleted_at = now()"
        " WHERE owner_id = %s AND note_id = ANY(%s) AND deleted_at IS NULL",
        [owner_id, gone],
    )


async def restore_batch(conn: Conn, owner_id: uuid.UUID, batch: uuid.UUID) -> None:
    """The rest of a batch: inside what came back, where it was."""
    await conn.execute(
        "UPDATE note_folders SET trashed_at = NULL, trash_batch = NULL"
        " WHERE owner_id = %s AND trash_batch = %s AND deleted_at IS NULL",
        [owner_id, batch],
    )
    await conn.execute(
        "UPDATE notes SET trashed_at = NULL, trash_batch = NULL"
        " WHERE owner_id = %s AND trash_batch = %s AND deleted_at IS NULL",
        [owner_id, batch],
    )


# --- favourites ------------------------------------------------------------------


async def favourites(conn: Conn, owner_id: uuid.UUID) -> list[NoteSummary]:
    """One's live favourite notes, in their order."""
    cursor = await conn.execute(
        "SELECT n.id, n.folder_id, n.title, n.revision, n.updated_at"
        " FROM note_favourites AS f JOIN notes AS n"
        " ON n.owner_id = f.owner_id AND n.id = f.note_id"
        " WHERE f.owner_id = %s AND f.deleted_at IS NULL AND n.deleted_at IS NULL"
        " AND n.trashed_at IS NULL"
        " ORDER BY f.position, f.id",
        [owner_id],
    )
    return [_summary(r) for r in await cursor.fetchall()]


async def favourite_ids(conn: Conn, owner_id: uuid.UUID) -> list[uuid.UUID]:
    """The notes of one's live favourites in their order; locked until the
    transaction ends, so an order checked against them is still right."""
    cursor = await conn.execute(
        "SELECT f.note_id FROM note_favourites AS f JOIN notes AS n"
        " ON n.owner_id = f.owner_id AND n.id = f.note_id"
        " WHERE f.owner_id = %s AND f.deleted_at IS NULL AND n.deleted_at IS NULL"
        " AND n.trashed_at IS NULL"
        " ORDER BY f.position, f.id FOR UPDATE OF f",
        [owner_id],
    )
    return [r[0] for r in await cursor.fetchall()]


async def order_favourites(
    conn: Conn, owner_id: uuid.UUID, note_ids: list[uuid.UUID]
) -> None:
    """Positions 0, 1, 2, ... in this order; only a row that moved changes,
    so only it gets a new revision for the clients that sync."""
    await conn.execute(
        "UPDATE note_favourites AS f SET position = given.place - 1"
        " FROM unnest(%s::uuid[]) WITH ORDINALITY AS given(note_id, place)"
        " WHERE f.owner_id = %s AND f.note_id = given.note_id"
        " AND f.deleted_at IS NULL AND f.position <> given.place - 1",
        [note_ids, owner_id],
    )


async def is_favourite(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM note_favourites"
        " WHERE owner_id = %s AND note_id = %s AND deleted_at IS NULL",
        [owner_id, note_id],
    )
    return await cursor.fetchone() is not None


async def count_favourites(conn: Conn, owner_id: uuid.UUID) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM note_favourites"
        " WHERE owner_id = %s AND deleted_at IS NULL",
        [owner_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def add_favourite(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> None:
    """At the end; a tombstone of the same note comes back to life."""
    # revision and the timestamps come from the sync trigger.
    await conn.execute(
        "INSERT INTO note_favourites (id, owner_id, note_id, position, created_at,"
        " updated_at) VALUES (%s, %s, %s, (SELECT coalesce(max(position) + 1, 0)"
        " FROM note_favourites WHERE owner_id = %s AND deleted_at IS NULL),"
        " now(), now())"
        " ON CONFLICT (owner_id, note_id) DO UPDATE"
        " SET deleted_at = NULL, position = EXCLUDED.position"
        " WHERE note_favourites.deleted_at IS NOT NULL",
        [uuid.uuid7(), owner_id, note_id, owner_id],
    )


async def remove_favourite(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> bool:
    """A tombstone, for clients that were offline; False if it was none."""
    cursor = await conn.execute(
        "UPDATE note_favourites SET deleted_at = now()"
        " WHERE owner_id = %s AND note_id = %s AND deleted_at IS NULL",
        [owner_id, note_id],
    )
    return cursor.rowcount == 1


# --- links -----------------------------------------------------------------------


async def replace_links(
    conn: Conn, owner_id: uuid.UUID, source_id: uuid.UUID, targets: list[str]
) -> None:
    """What a note links to, now: the old links go, these come."""
    await conn.execute(
        "DELETE FROM note_links WHERE owner_id = %s AND source_id = %s",
        [owner_id, source_id],
    )
    if not targets:
        return
    # One statement for all of them; each value is still a parameter.
    await conn.execute(
        "INSERT INTO note_links (id, owner_id, source_id, target, created_at,"
        " updated_at) SELECT link_id, %s, %s, target, now(), now()"
        " FROM unnest(%s::uuid[], %s::text[]) AS link (link_id, target)",
        [owner_id, source_id, [uuid.uuid7() for _ in targets], targets],
    )


async def replace_tags(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, tags: list[str]
) -> None:
    """The tags a note has, now: the old ones go, these come."""
    await conn.execute(
        "DELETE FROM note_tags WHERE owner_id = %s AND note_id = %s",
        [owner_id, note_id],
    )
    if not tags:
        return
    await conn.execute(
        "INSERT INTO note_tags (id, owner_id, note_id, tag, created_at, updated_at)"
        " SELECT tag_id, %s, %s, tag, now(), now()"
        " FROM unnest(%s::uuid[], %s::text[]) AS t (tag_id, tag)",
        [owner_id, note_id, [uuid.uuid7() for _ in tags], tags],
    )


async def tag_counts(conn: Conn, owner_id: uuid.UUID, *, limit: int) -> list[TagCount]:
    """One's tags, by tag, with how many live notes have each."""
    cursor = await conn.execute(
        "SELECT t.tag, count(*) FROM note_tags AS t JOIN notes AS n"
        " ON n.owner_id = t.owner_id AND n.id = t.note_id"
        " WHERE t.owner_id = %s AND n.deleted_at IS NULL AND n.trashed_at IS NULL"
        " GROUP BY t.tag ORDER BY t.tag LIMIT %s",
        [owner_id, limit],
    )
    return [TagCount(tag=r[0], notes=r[1]) for r in await cursor.fetchall()]


async def tagged_notes(
    conn: Conn, owner_id: uuid.UUID, tag: str, *, limit: int, offset: int
) -> list[NoteSummary]:
    """One's live notes with `tag`, most recently changed first."""
    cursor = await conn.execute(
        "SELECT n.id, n.folder_id, n.title, n.revision, n.updated_at"
        " FROM note_tags AS t JOIN notes AS n"
        " ON n.owner_id = t.owner_id AND n.id = t.note_id"
        " WHERE t.owner_id = %s AND t.tag = %s AND n.deleted_at IS NULL"
        " AND n.trashed_at IS NULL"
        " ORDER BY n.revision DESC LIMIT %s OFFSET %s",
        [owner_id, tag, limit, offset],
    )
    return [_summary(r) for r in await cursor.fetchall()]


async def linking_notes(
    conn: Conn, owner_id: uuid.UUID, targets: list[str], *, limit: int
) -> list[tuple[NoteSummary, str]]:
    """One's live notes with a link to one of `targets`, and that link."""
    cursor = await conn.execute(
        "SELECT n.id, n.folder_id, n.title, n.revision, n.updated_at, l.target"
        " FROM note_links AS l JOIN notes AS n"
        " ON n.owner_id = l.owner_id AND n.id = l.source_id"
        " WHERE l.owner_id = %s AND l.target = ANY(%s) AND n.deleted_at IS NULL"
        " AND n.trashed_at IS NULL"
        " ORDER BY lower(n.title), n.id LIMIT %s",
        [owner_id, targets, limit],
    )
    return [(_summary(r[:5]), r[5]) for r in await cursor.fetchall()]


# --- folders ---------------------------------------------------------------------


async def insert_folder(
    conn: Conn,
    folder_id: uuid.UUID,
    owner_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    name: str,
) -> Folder:
    cursor = await conn.execute(
        "INSERT INTO note_folders (id, owner_id, parent_id, name, created_at,"
        " updated_at) VALUES (%s, %s, %s, %s, now(), now())"
        " RETURNING id, parent_id, name, revision",
        [folder_id, owner_id, parent_id, name],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    return _folder(row)


async def get_folder(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID, lock: Lock = Lock.NONE
) -> Folder | None:
    cursor = await conn.execute(_GET_FOLDER[lock], [folder_id, owner_id])
    row = await cursor.fetchone()
    return None if row is None else _folder(row)


async def all_folders(
    conn: Conn, owner_id: uuid.UUID, lock: Lock = Lock.NONE
) -> list[Folder]:
    cursor = await conn.execute(_ALL_FOLDERS[lock], [owner_id])
    return [_folder(r) for r in await cursor.fetchall()]


async def count_folders(conn: Conn, owner_id: uuid.UUID) -> int:
    """With what is in the trash, until it is emptied: like count_notes."""
    cursor = await conn.execute(
        "SELECT count(*) FROM note_folders WHERE owner_id = %s AND deleted_at IS NULL",
        [owner_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def rename_folder(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID, base_revision: int, name: str
) -> Folder | None:
    cursor = await conn.execute(
        "UPDATE note_folders SET name = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s"
        " RETURNING id, parent_id, name, revision",
        [name, folder_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _folder(row)


async def move_folder(
    conn: Conn,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID,
    base_revision: int,
    parent_id: uuid.UUID | None,
) -> Folder | None:
    cursor = await conn.execute(
        "UPDATE note_folders SET parent_id = %s"
        " WHERE id = %s AND owner_id = %s AND deleted_at IS NULL"
        " AND trashed_at IS NULL AND revision = %s"
        " RETURNING id, parent_id, name, revision",
        [parent_id, folder_id, owner_id, base_revision],
    )
    row = await cursor.fetchone()
    return None if row is None else _folder(row)


async def trash_folders(
    conn: Conn, owner_id: uuid.UUID, folder_ids: list[uuid.UUID], batch: uuid.UUID
) -> None:
    """These folders and the notes in them, into the trash as one batch; what
    is in it already stays in its own."""
    await conn.execute(
        "UPDATE note_folders SET trashed_at = now(), trash_batch = %s"
        " WHERE owner_id = %s AND id = ANY(%s) AND deleted_at IS NULL"
        " AND trashed_at IS NULL",
        [batch, owner_id, folder_ids],
    )
    await conn.execute(
        "UPDATE notes SET trashed_at = now(), trash_batch = %s"
        " WHERE owner_id = %s AND folder_id = ANY(%s) AND deleted_at IS NULL"
        " AND trashed_at IS NULL",
        [batch, owner_id, folder_ids],
    )


# --- attachments -------------------------------------------------------------------


def _attachment(row: TupleRow) -> Attachment:
    return Attachment(*row)


async def attachments(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> list[Attachment]:
    """A live note's attachments, by name: none of one in the trash."""
    cursor = await conn.execute(
        "SELECT a.id, a.note_id, a.name, a.content_type, a.size, a.sha256,"
        " a.revision FROM note_attachments AS a JOIN notes AS n"
        " ON n.owner_id = a.owner_id AND n.id = a.note_id"
        " WHERE a.owner_id = %s AND a.note_id = %s AND a.deleted_at IS NULL"
        " AND n.deleted_at IS NULL AND n.trashed_at IS NULL"
        " ORDER BY lower(a.name), a.id",
        [owner_id, note_id],
    )
    return [_attachment(r) for r in await cursor.fetchall()]


async def get_attachment(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, attachment_id: uuid.UUID
) -> Attachment | None:
    cursor = await conn.execute(
        "SELECT a.id, a.note_id, a.name, a.content_type, a.size, a.sha256,"
        " a.revision FROM note_attachments AS a JOIN notes AS n"
        " ON n.owner_id = a.owner_id AND n.id = a.note_id"
        " WHERE a.id = %s AND a.owner_id = %s AND a.note_id = %s"
        " AND a.deleted_at IS NULL"
        " AND n.deleted_at IS NULL AND n.trashed_at IS NULL",
        [attachment_id, owner_id, note_id],
    )
    row = await cursor.fetchone()
    return None if row is None else _attachment(row)


async def count_attachments(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM note_attachments"
        " WHERE owner_id = %s AND note_id = %s AND deleted_at IS NULL",
        [owner_id, note_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def attachment_bytes(conn: Conn, owner_id: uuid.UUID) -> int:
    """All one stores, with what is in the trash: like count_notes."""
    cursor = await conn.execute(
        "SELECT coalesce(sum(size), 0) FROM note_attachments"
        " WHERE owner_id = %s AND deleted_at IS NULL",
        [owner_id],
    )
    row = await cursor.fetchone()
    return 0 if row is None else int(row[0])


async def insert_attachment(
    conn: Conn, owner_id: uuid.UUID, item: Attachment
) -> Attachment:
    # revision and the timestamps come from the sync trigger.
    cursor = await conn.execute(
        "INSERT INTO note_attachments AS a (id, owner_id, note_id, name,"
        " content_type, size, sha256, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now())"
        " RETURNING a.id, a.note_id, a.name, a.content_type, a.size, a.sha256,"
        " a.revision",
        [
            item.id,
            owner_id,
            item.note_id,
            item.name,
            item.content_type,
            item.size,
            item.sha256,
        ],
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    return _attachment(row)


async def delete_attachment(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, attachment_id: uuid.UUID
) -> bool:
    """A tombstone, for offline clients; the name goes with the file."""
    cursor = await conn.execute(
        "UPDATE note_attachments AS a SET name = '', deleted_at = now()"
        " FROM notes AS n"
        " WHERE a.id = %s AND a.owner_id = %s AND a.note_id = %s"
        " AND a.deleted_at IS NULL AND n.owner_id = a.owner_id"
        " AND n.id = a.note_id AND n.deleted_at IS NULL AND n.trashed_at IS NULL",
        [attachment_id, owner_id, note_id],
    )
    return cursor.rowcount == 1


# --- objects to remove (N5c) ------------------------------------------------------


async def queue_removal(conn: Conn, key: uuid.UUID) -> None:
    await conn.execute(
        "INSERT INTO note_object_removals (id, created_at, updated_at)"
        " VALUES (%s, now(), now()) ON CONFLICT (id) DO NOTHING",
        [key],
    )


async def dequeue_removal(conn: Conn, key: uuid.UUID) -> bool:
    """False if it was not queued (any more): the job may have taken it."""
    cursor = await conn.execute(
        "DELETE FROM note_object_removals WHERE id = %s RETURNING id", [key]
    )
    return await cursor.fetchone() is not None


async def queued_removals(
    conn: Conn, older_than: timedelta, limit: int
) -> list[uuid.UUID]:
    """The oldest keys, locked until the transaction ends: an upload that
    takes its key back meanwhile waits, then finds it gone. SKIP LOCKED: two
    jobs at once never take the same key."""
    cursor = await conn.execute(
        "SELECT id FROM note_object_removals WHERE created_at <= now() - %s"
        " ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED",
        [older_than, limit],
    )
    return [r[0] for r in await cursor.fetchall()]


# --- versions (N6a) ---------------------------------------------------------------


async def version_kept_since(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, since: timedelta
) -> bool:
    cursor = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM note_versions WHERE owner_id = %s"
        " AND note_id = %s AND created_at > now() - %s)",
        [owner_id, note_id, since],
    )
    row = await cursor.fetchone()
    return row is not None and bool(row[0])


async def insert_version(
    conn: Conn, owner_id: uuid.UUID, note: Note, keep: int
) -> None:
    """The note's text as it is now; then only the newest `keep` stay."""
    await conn.execute(
        "INSERT INTO note_versions (id, owner_id, note_id, body, saved_at,"
        " created_at, updated_at) VALUES (%s, %s, %s, %s, %s, now(), now())",
        [uuid.uuid7(), owner_id, note.id, note.body, note.updated_at],
    )
    await conn.execute(
        "DELETE FROM note_versions WHERE owner_id = %s AND note_id = %s"
        " AND id NOT IN (SELECT id FROM note_versions"
        " WHERE owner_id = %s AND note_id = %s"
        " ORDER BY created_at DESC, id DESC LIMIT %s)",
        [owner_id, note.id, owner_id, note.id, keep],
    )


async def versions(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> list[VersionSummary]:
    """Newest first; only of a live note (the caller checked it is)."""
    cursor = await conn.execute(
        "SELECT id, saved_at FROM note_versions WHERE owner_id = %s"
        " AND note_id = %s ORDER BY created_at DESC, id DESC",
        [owner_id, note_id],
    )
    return [VersionSummary(id=r[0], saved_at=r[1]) for r in await cursor.fetchall()]


async def get_version(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, version_id: uuid.UUID
) -> NoteVersion | None:
    """One's own version of one's own live note, not in the trash."""
    cursor = await conn.execute(
        "SELECT v.id, v.note_id, v.body, v.saved_at FROM note_versions AS v"
        " JOIN notes AS n ON n.id = v.note_id AND n.owner_id = v.owner_id"
        " WHERE v.id = %s AND v.owner_id = %s AND v.note_id = %s"
        " AND n.deleted_at IS NULL AND n.trashed_at IS NULL",
        [version_id, owner_id, note_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return NoteVersion(id=row[0], note_id=row[1], body=row[2], saved_at=row[3])


# --- the graph (N6d) --------------------------------------------------------------


async def all_links(
    conn: Conn, owner_id: uuid.UUID, *, limit: int
) -> list[tuple[uuid.UUID, str]]:
    """Every link of one's live notes, as written: from which note, to what."""
    cursor = await conn.execute(
        "SELECT l.source_id, l.target FROM note_links AS l JOIN notes AS n"
        " ON n.owner_id = l.owner_id AND n.id = l.source_id"
        " WHERE l.owner_id = %s AND n.deleted_at IS NULL AND n.trashed_at IS NULL"
        " ORDER BY l.source_id, l.target LIMIT %s",
        [owner_id, limit],
    )
    return [(r[0], r[1]) for r in await cursor.fetchall()]
