"""Notes: a user's own plain-text notes (ADR-0006).

Only the owner can see or change a note. For anyone else it does not exist,
so the answer never tells which ids are in use. A change names the revision
it started from and is refused when the note changed since: never silently
overwritten (ADR-0002).
"""

import re
import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.notes import repo
from cloud.modules.notes.models import Note, NoteSummary

type Conn = AsyncConnection[TupleRow]

MAX_TITLE_LENGTH = 200
# 15000 characters of up to 4 bytes still fit the app's 64 KB request limit
# in a multipart form (ADR-0006); the database allows up to 100000.
MAX_BODY_LENGTH = 15_000
MAX_QUERY_LENGTH = 200
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100

# Control characters can hide text or act on a terminal that shows it.
# A title is one line; a body keeps its tabs and newlines.
_TITLE_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BODY_FORBIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class InvalidNoteError(Exception):
    """The title, body or page is not acceptable; the message says why."""


class NoteNotFoundError(Exception):
    """Missing, deleted, or someone else's: deliberately the same answer."""


class NoteConflictError(Exception):
    """The note changed since the revision the change started from."""

    def __init__(self, current: Note) -> None:
        super().__init__("the note changed in the meantime")
        self.current = current


async def create_note(
    conn: Conn, owner_id: uuid.UUID, *, title: str, body: str
) -> Note:
    note = await repo.insert_note(
        conn, uuid.uuid7(), owner_id, _check_title(title), _check_body(body)
    )
    await _audit(conn, "notes.created", owner_id, note.id)
    return note


async def get_note(conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID) -> Note:
    note = await repo.get_note(conn, owner_id, note_id)
    if note is None:
        raise NoteNotFoundError
    return note


async def list_notes(
    conn: Conn,
    owner_id: uuid.UUID,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> list[NoteSummary]:
    if not 1 <= limit <= MAX_PAGE_SIZE or offset < 0:
        raise InvalidNoteError("invalid page")
    return await repo.list_notes(conn, owner_id, limit=limit, offset=offset)


async def search_notes(
    conn: Conn,
    owner_id: uuid.UUID,
    query: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> list[NoteSummary]:
    """One's own notes that match, best match first."""
    query = query.strip()
    if not query or len(query) > MAX_QUERY_LENGTH or _TITLE_FORBIDDEN.search(query):
        raise InvalidNoteError("invalid search")
    if not 1 <= limit <= MAX_PAGE_SIZE or offset < 0:
        raise InvalidNoteError("invalid page")
    return await repo.search_notes(conn, owner_id, query, limit=limit, offset=offset)


async def update_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    *,
    base_revision: int,
    title: str,
    body: str,
) -> Note:
    note = await repo.update_note(
        conn, owner_id, note_id, base_revision, _check_title(title), _check_body(body)
    )
    if note is None:
        raise await _why_not_changed(conn, owner_id, note_id)
    await _audit(conn, "notes.updated", owner_id, note.id)
    return note


async def delete_note(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, *, base_revision: int
) -> None:
    if not await repo.delete_note(conn, owner_id, note_id, base_revision):
        raise await _why_not_changed(conn, owner_id, note_id)
    await _audit(conn, "notes.deleted", owner_id, note_id)


async def _why_not_changed(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> NoteNotFoundError | NoteConflictError:
    current = await repo.get_note(conn, owner_id, note_id)
    if current is None:
        return NoteNotFoundError()
    return NoteConflictError(current)


def _check_title(title: str) -> str:
    title = title.strip()
    if len(title) > MAX_TITLE_LENGTH:
        raise InvalidNoteError(
            f"the title is longer than {MAX_TITLE_LENGTH} characters"
        )
    if _TITLE_FORBIDDEN.search(title):
        raise InvalidNoteError("the title must be one line of plain text")
    return title


def _check_body(body: str) -> str:
    # A textarea sends \r\n; stored as \n, the same from every client.
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    if len(body) > MAX_BODY_LENGTH:
        raise InvalidNoteError(f"the text is longer than {MAX_BODY_LENGTH} characters")
    if _BODY_FORBIDDEN.search(body):
        raise InvalidNoteError("the text contains control characters")
    return body


async def _audit(
    conn: Conn, action: str, owner_id: uuid.UUID, note_id: uuid.UUID
) -> None:
    # Only the id: a title or text is personal data and stays out of the log.
    await record(
        conn,
        AuditEvent(
            action=action,
            outcome=Outcome.SUCCESS,
            actor_id=owner_id,
            target_type="note",
            target_id=str(note_id),
        ),
    )
