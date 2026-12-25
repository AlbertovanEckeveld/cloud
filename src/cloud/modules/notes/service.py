"""Notes: a user's own Markdown notes in a tree of folders (ADR-0006).

Only the owner can see or change a note or folder. For anyone else it does
not exist, so the answer never tells which ids are in use. A change names
the revision it started from and is refused when the row changed since:
never silently overwritten (ADR-0002).
"""

import re
import uuid
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.core.storage import (
    Bucket,
    ObjectNotFoundError,
    ObjectStream,
    ObjectTooLargeError,
    Storage,
    StorageError,
)
from cloud.modules.notes import attachments as files
from cloud.modules.notes import links, markdown, note_templates, repo, tags
from cloud.modules.notes.errors import (
    AttachmentTooLargeError,
    FavouritesChangedError,
    FolderConflictError,
    FolderNotFoundError,
    InvalidMoveError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
    NoteConflictError,
    NoteNotFoundError,
)
from cloud.modules.notes.links import Resolution, Resolver
from cloud.modules.notes.models import (
    Attachment,
    Changed,
    Folder,
    FolderNode,
    Graph,
    Note,
    NoteSummary,
    NoteVersion,
    TagCount,
    TrashBatch,
    Trashed,
    Tree,
    VersionSummary,
)

type Conn = AsyncConnection[TupleRow]

MAX_TITLE_LENGTH = 200
MAX_FOLDER_NAME_LENGTH = 100
# 15000 characters of up to 4 bytes still fit the app's 64 KB request limit
# in a multipart form (ADR-0006); the database allows up to 100000.
MAX_BODY_LENGTH = 15_000
MAX_QUERY_LENGTH = 200
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
# Enough for any real use, and a bound on what one user can make the server do.
MAX_NOTES = 10_000
MAX_FOLDERS = 1_000
MAX_FOLDER_DEPTH = 10
# The daily clean-up empties what lies in the trash longer than this.
TRASH_DAYS = 30
# Attachments (N5): per file, per note, and all of one's own together
# (with what is in the trash, until it is emptied).
MAX_ATTACHMENT_SIZE = 20 * 1024 * 1024
MAX_ATTACHMENTS = 100
MAX_ATTACHMENT_BYTES = 1024 * 1024 * 1024
# The graph (N6d): what a browser still draws smoothly; and the links read.
MAX_GRAPH_NOTES = 1_000
MAX_GRAPH_LINKS = 20_000
# The daily note (N6c): its folder at the top, and the template it starts
# from if there is one.
DAILY_FOLDER = "Dagboek"
DAILY_TEMPLATE = "Dagnotitie"
MAX_DAILY_TRIES = 2
# Versions (N6a): while one types (a save each second) one version in this
# time is enough; and at most so many per note, the newest.
VERSION_EVERY = timedelta(minutes=10)
MAX_VERSIONS = 100
# Removing objects (N5c): a key queued this recently may be an upload still
# being stored (20 MB, even over a slow line, takes minutes); and so many a
# day, so that one run stays short.
REMOVAL_DELAY = timedelta(hours=1)
MAX_REMOVALS = 1000
# Restoring: a name taken in the meantime gets this, then " (teruggezet 2)"...
RESTORED = " (teruggezet)"
MAX_RESTORE_TRIES = 100
UNTITLED = "Naamloos"
MAX_BACKLINKS = 500
# Notes whose links one change rewrites, and the stored links it reads: a
# bound on what one rename can make the server do.
MAX_RELINKED = 1_000
MAX_LINK_ROWS = 5_000
# The tags the side shows: far more than a person keeps apart.
MAX_TAGS_SHOWN = 1_000
MAX_FAVOURITES = 200  # a list at the top of the tree, not a second tree

# Control characters can hide text or act on a terminal that shows it.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BODY_FORBIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# These would break a [[link|alias]], #heading or ^block reference, or a path.
_NAME_FORBIDDEN = re.compile(r"[\[\]#^|\\/]")


# --- notes -----------------------------------------------------------------------


async def create_note(
    conn: Conn,
    owner_id: uuid.UUID,
    *,
    title: str,
    body: str,
    folder_id: uuid.UUID | None = None,
) -> Note:
    async with conn.transaction():  # see _unique_name
        title, body = _check_title(title), _check_body(body)
        if folder_id is not None:
            await _live_folder(conn, owner_id, folder_id, repo.Lock.SHARE)
        if await repo.count_notes(conn, owner_id) >= MAX_NOTES:
            raise LimitReachedError
        async with _unique_name(conn):
            note = await repo.insert_note(
                conn, uuid.uuid7(), owner_id, folder_id, title, body
            )
        await repo.replace_links(conn, owner_id, note.id, markdown.link_targets(body))
        await repo.replace_tags(conn, owner_id, note.id, markdown.tags_of(body))
        await _audit(conn, "notes.created", owner_id, "note", note.id)
    return note


async def create_untitled_note(
    conn: Conn,
    owner_id: uuid.UUID,
    *,
    folder_id: uuid.UUID | None = None,
    body: Callable[[str], str] = lambda _title: "",
) -> Note:
    """A note named "Naamloos", or "Naamloos 2" and so on if taken; empty,
    or with the text `body` gives for that title.

    A new note opens at once, without a form for its name first.
    """
    async with conn.transaction():  # see _unique_name
        if folder_id is not None:
            await _live_folder(conn, owner_id, folder_id, repo.Lock.SHARE)
        taken = await repo.titles_in_folder(conn, owner_id, folder_id)
    # Bounded: at most one free name per note the user can have.
    for number in range(1, MAX_NOTES + 2):
        title = UNTITLED if number == 1 else f"{UNTITLED} {number}"
        if title.lower() not in taken:
            # Someone (another tab) may take it meanwhile: then the error.
            return await create_note(
                conn, owner_id, title=title, body=body(title), folder_id=folder_id
            )
    raise LimitReachedError


async def daily_note(conn: Conn, owner_id: uuid.UUID, *, now: datetime) -> Note:
    """Today's note (N6c): "2026-03-07" in the top folder "Dagboek"; made,
    with the folder if need be, the first time it is asked for, from the
    template "Dagnotitie" if there is one. `now`: in the installation's time
    zone (the route knows it).

    One transaction: at a limit nothing is made, not even the folder.
    """
    title = now.date().isoformat()
    async with conn.transaction():
        # Twice at most: a second request may make the folder or the note
        # between our look and our insert; then we find it the next time.
        for _ in range(MAX_DAILY_TRIES):
            try:
                return await _daily_note(conn, owner_id, title, now)
            except NameTakenError:
                continue
    raise NameTakenError


async def _daily_note(
    conn: Conn, owner_id: uuid.UUID, title: str, now: datetime
) -> Note:
    of = await tree(conn, owner_id)
    name = DAILY_FOLDER.lower()
    node = next((n for n in of.folders if n.folder.name.lower() == name), None)
    if node is None:
        folder_id = (await create_folder(conn, owner_id, name=DAILY_FOLDER)).id
    else:
        folder_id = node.folder.id
        written = next((n for n in node.notes if n.title.lower() == title), None)
        if written is not None:
            return await get_note(conn, owner_id, written.id)
    text = ""
    template = next(
        (
            t
            for t in await templates(conn, owner_id)
            if t.title.lower() == DAILY_TEMPLATE.lower()
        ),
        None,
    )
    if template is not None:
        text = note_templates.fill(
            (await get_note(conn, owner_id, template.id)).body, title=title, now=now
        )
    return await create_note(
        conn, owner_id, title=title, body=text, folder_id=folder_id
    )


async def templates(conn: Conn, owner_id: uuid.UUID) -> list[NoteSummary]:
    """One's templates, by title (N6b)."""
    found = templates_folder(await tree(conn, owner_id))
    return [] if found is None else list(found.notes)


def templates_folder(of: Tree) -> FolderNode | None:
    """The top folder "Sjablonen", whatever the case; its own notes (not
    those in folders inside it) are the templates."""
    name = note_templates.FOLDER.lower()
    return next((n for n in of.folders if n.folder.name.lower() == name), None)


async def create_from_template(
    conn: Conn,
    owner_id: uuid.UUID,
    template_id: uuid.UUID,
    *,
    folder_id: uuid.UUID | None,
    now: datetime,
) -> Note:
    """A new note, "Naamloos", with the template's text filled in. `now`:
    in the installation's time zone (the route knows it)."""
    template = next(
        (t for t in await templates(conn, owner_id) if t.id == template_id), None
    )
    if template is None:
        raise NoteNotFoundError  # not one's own, or not a template
    text = (await get_note(conn, owner_id, template.id)).body
    return await create_untitled_note(
        conn,
        owner_id,
        folder_id=folder_id,
        body=lambda title: note_templates.fill(text, title=title, now=now),
    )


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
    """One's own notes, most recently changed first."""
    _check_page(limit, offset)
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
    if not query or len(query) > MAX_QUERY_LENGTH or _CONTROL.search(query):
        raise InvalidNoteError("invalid search")
    _check_page(limit, offset)
    return await repo.search_notes(conn, owner_id, query, limit=limit, offset=offset)


async def tagged_notes(
    conn: Conn,
    owner_id: uuid.UUID,
    tag: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> list[NoteSummary]:
    """One's own notes with this tag, or a tag under it; last changed first."""
    found = tags.normalize(tag)
    if found is None:
        raise InvalidNoteError("invalid tag")
    _check_page(limit, offset)
    return await repo.tagged_notes(conn, owner_id, found, limit=limit, offset=offset)


async def update_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    *,
    base_revision: int,
    title: str,
    body: str,
) -> Changed[Note]:
    async with conn.transaction():  # see _unique_name
        title, body = _check_title(title), _check_body(body)
        # Most saves keep the title: only a new one makes links to it change.
        current = await repo.get_note(conn, owner_id, note_id)
        renamed = current is not None and current.title.lower() != title.lower()
        plan = (
            await _links_into(conn, owner_id, lambda _: [note_id]) if renamed else None
        )
        async with _unique_name(conn):
            note = await repo.update_note(
                conn, owner_id, note_id, base_revision, title, body
            )
        if note is None:
            raise await _why_note_unchanged(conn, owner_id, note_id)
        if current is not None and current.body != body:
            # Saved over base_revision, so `current` is the text replaced.
            await _keep_version(conn, owner_id, current, always=False)
        await _text_changed(conn, owner_id, note.id, body)
        await _audit(conn, "notes.updated", owner_id, "note", note.id)
        relinked = () if plan is None else await _relink(conn, owner_id, plan)
    return Changed(note, relinked)


async def rename_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    *,
    base_revision: int,
    title: str,
) -> Changed[Note]:
    """Only the title, from the tree: the text stays as it is."""
    title = _check_title(title)
    async with conn.transaction():  # see _unique_name
        plan = await _links_into(conn, owner_id, lambda _: [note_id])
        async with _unique_name(conn):
            note = await repo.rename_note(conn, owner_id, note_id, base_revision, title)
        if note is None:
            raise await _why_note_unchanged(conn, owner_id, note_id)
        await _audit(conn, "notes.renamed", owner_id, "note", note.id)
        relinked = await _relink(conn, owner_id, plan)
    return Changed(note, relinked)


async def move_note(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    *,
    base_revision: int,
    folder_id: uuid.UUID | None,
) -> Changed[Note]:
    """Into another folder, or to the top (None)."""
    async with conn.transaction():  # see _unique_name
        if folder_id is not None:
            await _live_folder(conn, owner_id, folder_id, repo.Lock.SHARE)
        plan = await _links_into(conn, owner_id, lambda _: [note_id])
        async with _unique_name(conn):
            note = await repo.move_note(
                conn, owner_id, note_id, base_revision, folder_id
            )
        if note is None:
            raise await _why_note_unchanged(conn, owner_id, note_id)
        await _audit(conn, "notes.moved", owner_id, "note", note.id)
        relinked = await _relink(conn, owner_id, plan)
    return Changed(note, relinked)


async def delete_note(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, *, base_revision: int
) -> uuid.UUID:
    """Into the trash, with its content; the batch is what restore takes."""
    batch = uuid.uuid7()
    async with conn.transaction():
        if not await repo.trash_note(conn, owner_id, note_id, base_revision, batch):
            raise await _why_note_unchanged(conn, owner_id, note_id)
        await _audit(conn, "notes.deleted", owner_id, "note", note_id)
    return batch


async def set_favourite(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, *, on: bool
) -> None:
    """A favourite, or not; as it already is changes nothing. No revision is
    asked for: on and off name the end state, so nothing is overwritten."""
    async with conn.transaction():
        if await repo.get_note(conn, owner_id, note_id) is None:
            raise NoteNotFoundError
        if on == await repo.is_favourite(conn, owner_id, note_id):
            return
        if on:
            if await repo.count_favourites(conn, owner_id) >= MAX_FAVOURITES:
                raise LimitReachedError
            await repo.add_favourite(conn, owner_id, note_id)
        else:
            await repo.remove_favourite(conn, owner_id, note_id)
        event = "notes.favourite_added" if on else "notes.favourite_removed"
        await _audit(conn, event, owner_id, "note", note_id)


async def order_favourites(
    conn: Conn, owner_id: uuid.UUID, note_ids: Sequence[uuid.UUID]
) -> None:
    """One's favourites in a new order (dragged). The order must name exactly
    the favourites there are: one added or taken off elsewhere in the
    meantime is a conflict, never silently left out or put back."""
    given = list(note_ids)
    async with conn.transaction():
        current = await repo.favourite_ids(conn, owner_id)
        if len(given) != len(current) or set(given) != set(current):
            raise FavouritesChangedError
        if given == current:
            return
        await repo.order_favourites(conn, owner_id, given)
        await _audit(conn, "notes.favourites_ordered", owner_id, "user", owner_id)


# --- attachments (N5) ---------------------------------------------------------------


async def attachments(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> list[Attachment]:
    return await repo.attachments(conn, owner_id, note_id)


async def add_attachment(
    conn: Conn,
    storage: Storage,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    *,
    name: str,
    chunks: AsyncIterable[bytes],
) -> Attachment:
    """A file for one's own live note. First the key in the removal queue,
    then the object, then the row, which takes the key out of the queue
    (ADR-0005, N5c): a failure in between leaves an object that the daily
    job removes, and never a row without an object."""
    cleaned = files.clean_name(name)
    if cleaned is None:
        raise InvalidNoteError("invalid attachment name")
    key = uuid.uuid7()
    async with conn.transaction():
        room = await _room_for_attachment(conn, owner_id, note_id)
        await repo.queue_removal(conn, key)
    head = bytearray()

    async def sniffed() -> AsyncIterator[bytes]:
        async for chunk in chunks:
            if len(head) < files.SNIFF_BYTES:
                head.extend(chunk[: files.SNIFF_BYTES - len(head)])
            yield chunk

    try:
        stored = await storage.put(Bucket.NOTES, key, sniffed(), max_size=room)
    except ObjectTooLargeError:
        raise AttachmentTooLargeError from None
    try:
        async with conn.transaction():
            # Checked again, the note locked: two uploads at once stay within.
            if await repo.get_note_for_update(conn, owner_id, note_id) is None:
                raise NoteNotFoundError
            if stored.size > await _room_for_attachment(conn, owner_id, note_id):
                raise AttachmentTooLargeError
            if not await repo.dequeue_removal(conn, key):
                # The job took the key (an upload slower than REMOVAL_DELAY):
                # the object may be gone already.
                raise StorageError("upload outlived its key")
            item = Attachment(
                id=key,
                note_id=note_id,
                name=cleaned,
                content_type=files.content_type(bytes(head)),
                size=stored.size,
                sha256=stored.sha256,
                revision=0,
            )
            added = await _insert_attachment(conn, owner_id, item)
            await _audit(
                conn, "notes.attachment_added", owner_id, "note_attachment", key
            )
    except Exception:
        await _forget(storage, key)
        raise
    return added


async def open_attachment(
    conn: Conn,
    storage: Storage,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> tuple[Attachment, ObjectStream]:
    """An attachment of one's own live note, and its content to read."""
    async with conn.transaction():
        item = await repo.get_attachment(conn, owner_id, note_id, attachment_id)
        if item is None:
            raise NoteNotFoundError
        # Audited like any download (ADR-0005): who read which file.
        await _audit(
            conn, "notes.attachment_read", owner_id, "note_attachment", item.id
        )
    try:
        stream = await storage.open(Bucket.NOTES, item.id)
    except ObjectNotFoundError:
        raise NoteNotFoundError from None
    return item, stream


async def delete_attachment(
    conn: Conn,
    storage: Storage,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> None:
    """A tombstone first, then the object: once the row is gone nobody can
    reach the file, even if removing it fails."""
    async with conn.transaction():
        if not await repo.delete_attachment(conn, owner_id, note_id, attachment_id):
            raise NoteNotFoundError
        await _audit(
            conn, "notes.attachment_deleted", owner_id, "note_attachment", attachment_id
        )
    await _forget(storage, attachment_id)


async def _room_for_attachment(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> int:
    """How large the next file may be; refused if there is no room at all."""
    if await repo.get_note(conn, owner_id, note_id) is None:
        raise NoteNotFoundError
    if await repo.count_attachments(conn, owner_id, note_id) >= MAX_ATTACHMENTS:
        raise LimitReachedError
    left = MAX_ATTACHMENT_BYTES - await repo.attachment_bytes(conn, owner_id)
    if left <= 0:
        raise AttachmentTooLargeError
    return min(MAX_ATTACHMENT_SIZE, left)


async def _insert_attachment(
    conn: Conn, owner_id: uuid.UUID, item: Attachment
) -> Attachment:
    """Under its name, or "name (2)" and on while that is taken."""
    for number in range(1, MAX_RESTORE_TRIES + 1):
        name = item.name if number == 1 else files.numbered(item.name, number)
        try:
            async with conn.transaction():
                return await repo.insert_attachment(
                    conn, owner_id, replace(item, name=name)
                )
        except UniqueViolation:
            continue
    raise NameTakenError


async def _forget(storage: Storage, key: uuid.UUID) -> None:
    """At once, as far as it goes: the key stays queued, and the daily job
    removes it (again: an object that is gone already is no error)."""
    try:
        await storage.delete(Bucket.NOTES, key)
    except StorageError:
        # Already logged by storage, without details. Nobody can reach the
        # object without its row; the job removes it later.
        return


async def remove_queued_objects(conn: Conn, storage: Storage) -> None:
    """The daily job: objects of attachments that are gone, or that never
    came (a failed upload). Only what the queue names: never a guess."""
    keys = await repo.queued_removals(conn, REMOVAL_DELAY, MAX_REMOVALS)
    for key in keys:
        try:
            await storage.delete(Bucket.NOTES, key)
        except StorageError:
            # Logged by storage. Probably down: the rest stays queued too,
            # for tomorrow, rather than a failure logged for every key.
            return
        await repo.dequeue_removal(conn, key)


async def versions(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> list[VersionSummary]:
    """Of one's own live note, newest first."""
    await get_note(conn, owner_id, note_id)  # NoteNotFoundError otherwise
    return await repo.versions(conn, owner_id, note_id)


async def get_version(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, version_id: uuid.UUID
) -> NoteVersion:
    found = await repo.get_version(conn, owner_id, note_id, version_id)
    if found is None:
        raise NoteNotFoundError
    return found


async def restore_version(
    conn: Conn,
    owner_id: uuid.UUID,
    note_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    base_revision: int,
) -> Note:
    """The text of a version back, the title as it is. What it replaces is
    kept as a version first, so this can be undone the same way."""
    async with conn.transaction():
        version = await get_version(conn, owner_id, note_id, version_id)
        current = await repo.get_note_for_update(conn, owner_id, note_id)
        if current is None:
            raise NoteNotFoundError
        if current.revision != base_revision:
            raise NoteConflictError(current)
        body = _check_body(version.body)  # the limit may be lower by now
        await _keep_version(conn, owner_id, current, always=True)
        note = await repo.update_note(
            conn, owner_id, note_id, base_revision, current.title, body
        )
        if note is None:  # locked since it was read: cannot happen
            raise await _why_note_unchanged(conn, owner_id, note_id)
        await _text_changed(conn, owner_id, note.id, body)
        await _audit(conn, "notes.version_restored", owner_id, "note", note.id)
    return note


async def _keep_version(
    conn: Conn, owner_id: uuid.UUID, before: Note, *, always: bool
) -> None:
    """`before`: the note as it was, just before its text changes."""
    if not before.body:
        return  # nothing to put back
    if not always and await repo.version_kept_since(
        conn, owner_id, before.id, VERSION_EVERY
    ):
        return
    await repo.insert_version(conn, owner_id, before, MAX_VERSIONS)


async def _text_changed(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, body: str
) -> None:
    """What the text says, stored apart: its links and its tags."""
    await repo.replace_links(conn, owner_id, note_id, markdown.link_targets(body))
    await repo.replace_tags(conn, owner_id, note_id, markdown.tags_of(body))


async def graph(
    conn: Conn, owner_id: uuid.UUID, *, around: uuid.UUID | None = None
) -> Graph:
    """One's live notes and the [[links]] between them, as the reading view
    resolves them; around a note: it and its neighbours only. A link to a
    missing note or to itself is no line. More than MAX_GRAPH_NOTES: those
    with the most links."""
    of = await tree(conn, owner_id)
    resolver = Resolver(of)
    notes = {note.id: note for note in _all_notes(of.folders, of.notes)}
    found: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for source, target in await repo.all_links(conn, owner_id, limit=MAX_GRAPH_LINKS):
        if source not in notes:
            continue
        named = resolver.resolve(target, notes[source].folder_id).note_id
        if named is not None and named != source and named in notes:
            found.add((source, named))
    if around is not None:
        if around not in notes:
            raise NoteNotFoundError
        near = {around} | {b for a, b in found if a == around}
        near |= {a for a, b in found if b == around}
        notes = {key: note for key, note in notes.items() if key in near}
    degree = dict.fromkeys(notes, 0)
    for a, b in found:
        if a in degree and b in degree:
            degree[a] += 1
            degree[b] += 1
    # The note it is around comes first, whatever its links.
    ranked = sorted(
        notes.values(),
        key=lambda n: (n.id != around, -degree[n.id], n.title.lower(), n.id),
    )
    kept = ranked[:MAX_GRAPH_NOTES]
    ids = {note.id for note in kept}
    return Graph(
        notes=tuple(sorted(kept, key=lambda n: (n.title.lower(), n.id))),
        links=tuple(sorted((a, b) for a, b in found if a in ids and b in ids)),
        more=len(kept) < len(notes),
    )


def _all_notes(
    folders: Iterable[FolderNode], notes: Iterable[NoteSummary]
) -> Iterator[NoteSummary]:
    yield from notes
    for node in folders:
        yield from _all_notes(node.folders, node.notes)


async def backlinks(
    conn: Conn, owner_id: uuid.UUID, note: Note, resolver: Resolver
) -> list[NoteSummary]:
    """One's notes with a [[link]] that names this note, by title.

    A stored link only says what was written; whether it names this note
    depends on where the linking note is, so each is resolved again.
    """
    keys = list(resolver.keys(note.id))
    if not keys:
        return []
    candidates = await repo.linking_notes(conn, owner_id, keys, limit=MAX_BACKLINKS)
    found: dict[uuid.UUID, NoteSummary] = {}
    for source, target in candidates:
        named = resolver.resolve(target, source.folder_id).note_id
        if source.id != note.id and named == note.id:
            found.setdefault(source.id, source)
    return list(found.values())


async def resolve_link(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID, written: str
) -> Resolution:
    """Where a [[link]] in one's own note goes; `written` as between the [[ ]]."""
    key = links.normalize(written.partition("|")[0])
    if key is None:
        raise InvalidNoteError("not a link")
    note = await get_note(conn, owner_id, note_id)
    return Resolver(await tree(conn, owner_id)).resolve(key, note.folder_id)


# --- folders ---------------------------------------------------------------------


async def create_folder(
    conn: Conn, owner_id: uuid.UUID, *, name: str, parent_id: uuid.UUID | None = None
) -> Folder:
    async with conn.transaction():  # see _unique_name
        name = _check_name(name, MAX_FOLDER_NAME_LENGTH)
        folders = await repo.all_folders(conn, owner_id)
        if await repo.count_folders(conn, owner_id) >= MAX_FOLDERS:
            raise LimitReachedError
        if parent_id is not None:
            await _live_folder(conn, owner_id, parent_id, repo.Lock.SHARE)
            if _depth(_parents(folders), parent_id) + 1 > MAX_FOLDER_DEPTH:
                raise InvalidMoveError
        async with _unique_name(conn):
            folder = await repo.insert_folder(
                conn, uuid.uuid7(), owner_id, parent_id, name
            )
        await _audit(conn, "notes.folder_created", owner_id, "note_folder", folder.id)
    return folder


async def get_folder(conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID) -> Folder:
    return await _live_folder(conn, owner_id, folder_id, repo.Lock.NONE)


async def rename_folder(
    conn: Conn,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID,
    *,
    base_revision: int,
    name: str,
) -> Changed[Folder]:
    async with conn.transaction():  # see _unique_name
        name = _check_name(name, MAX_FOLDER_NAME_LENGTH)
        plan = await _links_into(conn, owner_id, lambda r: r.notes_under(folder_id))
        async with _unique_name(conn):
            folder = await repo.rename_folder(
                conn, owner_id, folder_id, base_revision, name
            )
        if folder is None:
            raise await _why_folder_unchanged(conn, owner_id, folder_id)
        await _audit(conn, "notes.folder_renamed", owner_id, "note_folder", folder.id)
        relinked = await _relink(conn, owner_id, plan)
    return Changed(folder, relinked)


async def move_folder(
    conn: Conn,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID,
    *,
    base_revision: int,
    parent_id: uuid.UUID | None,
) -> Changed[Folder]:
    """Into another folder, or to the top (None); never into itself."""
    async with conn.transaction():  # see _unique_name
        # All the user's folders, locked: two moves at once cannot make a loop
        # that neither would make alone.
        folders = await repo.all_folders(conn, owner_id, repo.Lock.UPDATE)
        parents = _parents(folders)
        if folder_id not in parents:
            raise FolderNotFoundError
        if parent_id is not None:
            if parent_id not in parents:
                raise FolderNotFoundError
            if folder_id in _ancestors(parents, parent_id):
                raise InvalidMoveError
            height = _height(_children(folders), folder_id)
            if _depth(parents, parent_id) + height > MAX_FOLDER_DEPTH:
                raise InvalidMoveError
        plan = await _links_into(conn, owner_id, lambda r: r.notes_under(folder_id))
        async with _unique_name(conn):
            folder = await repo.move_folder(
                conn, owner_id, folder_id, base_revision, parent_id
            )
        if folder is None:
            raise await _why_folder_unchanged(conn, owner_id, folder_id)
        await _audit(conn, "notes.folder_moved", owner_id, "note_folder", folder.id)
        relinked = await _relink(conn, owner_id, plan)
    return Changed(folder, relinked)


async def delete_folder(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID, *, base_revision: int
) -> uuid.UUID:
    """Into the trash with everything in it, as one batch."""
    batch = uuid.uuid7()
    async with conn.transaction():
        # All locked: nothing is put in or moved out between here and the end.
        folders = await repo.all_folders(conn, owner_id, repo.Lock.UPDATE)
        folder = next((f for f in folders if f.id == folder_id), None)
        if folder is None:
            raise FolderNotFoundError
        if folder.revision != base_revision:
            raise FolderConflictError(folder)
        inside = _under(_children(folders), folder_id)
        await repo.trash_folders(conn, owner_id, inside, batch)
        await _audit(conn, "notes.folder_deleted", owner_id, "note_folder", folder_id)
    return batch


async def restore(conn: Conn, owner_id: uuid.UUID, batch: uuid.UUID) -> Note | Folder:
    """Out of the trash: what went in together comes back together. To where
    it was if that is still there (and not too deep by now), else the top; a
    name taken in the meantime gets a suffix. The answer: what came back."""
    async with conn.transaction():
        folders = await repo.trashed_folders(conn, owner_id, batch)
        notes = await repo.trashed_notes(conn, owner_id, batch)
        in_batch = {f.id for f in folders}
        restored: list[Note | Folder] = []
        # Only what was on top of the batch moves or is renamed.
        for folder in folders:
            if folder.parent_id not in in_batch:
                restored.append(await _restore_folder(conn, owner_id, folder, folders))
        for note in notes:
            if note.folder_id not in in_batch:
                restored.append(await _restore_note(conn, owner_id, note))
        if not restored:
            raise NoteNotFoundError
        await repo.restore_batch(conn, owner_id, batch)
        first = restored[0]
        kind = "note" if isinstance(first, Note) else "note_folder"
        await _audit(conn, "notes.restored", owner_id, kind, first.id)
    return first


async def trash(conn: Conn, owner_id: uuid.UUID) -> list[TrashBatch]:
    """One's trash: each batch as what was on top of it, newest first."""
    batches: dict[uuid.UUID, list[Trashed]] = {}
    for item in await repo.trash_items(conn, owner_id):
        batches.setdefault(item.batch, []).append(item)
    shown = [_batch(batch, items) for batch, items in batches.items()]
    return sorted(shown, key=lambda b: (b.trashed_at, b.id), reverse=True)


def _batch(batch: uuid.UUID, items: list[Trashed]) -> TrashBatch:
    folders = {item.id for item in items if item.is_folder}
    # On top: a folder whose parent is not in it, else the one note.
    tops = [item for item in items if item.parent_id not in folders]
    top = min(tops, key=lambda item: (not item.is_folder, item.name))
    rest = [item for item in items if item is not top]
    return TrashBatch(
        id=batch,
        item_id=top.id,
        name=top.name,
        is_folder=top.is_folder,
        notes=sum(not item.is_folder for item in rest),
        folders=sum(item.is_folder for item in rest),
        trashed_at=top.trashed_at,
        expires_at=top.trashed_at + timedelta(days=TRASH_DAYS),
    )


async def empty_trash(conn: Conn, owner_id: uuid.UUID) -> None:
    """All of one's trash, gone for good: only tombstones stay."""
    async with conn.transaction():
        await repo.purge_trash(conn, owner_id, timedelta(0))
        await _audit(conn, "notes.trash_emptied", owner_id, "user", owner_id)


async def purge_old_trash(conn: Conn) -> None:
    """The daily job: what lies in anyone's trash longer than TRASH_DAYS."""
    older_than = timedelta(days=TRASH_DAYS)
    async with conn.transaction():
        for owner_id in await repo.owners_with_trash(conn, older_than):
            await repo.purge_trash(conn, owner_id, older_than)
            # Nobody did it: the clean-up, on the owner's behalf.
            await record(
                conn,
                AuditEvent(
                    action="notes.trash_purged",
                    outcome=Outcome.SUCCESS,
                    actor_id=None,
                    target_type="user",
                    target_id=str(owner_id),
                ),
            )


async def _restore_note(conn: Conn, owner_id: uuid.UUID, note: Note) -> Note:
    folder_id = note.folder_id
    if folder_id is not None and not await _is_live(conn, owner_id, folder_id):
        folder_id = None
    for title in _restored_names(note.title, MAX_TITLE_LENGTH):
        try:
            async with conn.transaction():
                back = await repo.restore_note(
                    conn, owner_id, note.id, folder_id, title
                )
        except UniqueViolation:
            continue
        if back is None:
            raise NoteNotFoundError
        return back
    raise NameTakenError


async def _restore_folder(
    conn: Conn, owner_id: uuid.UUID, folder: Folder, batch: list[Folder]
) -> Folder:
    parent_id = folder.parent_id
    if parent_id is not None:
        live = await repo.all_folders(conn, owner_id, repo.Lock.SHARE)
        parents = _parents(live)
        height = _height(_children(batch), folder.id)
        if parent_id not in parents or (
            _depth(parents, parent_id) + height > MAX_FOLDER_DEPTH
        ):
            parent_id = None
    for name in _restored_names(folder.name, MAX_FOLDER_NAME_LENGTH):
        try:
            async with conn.transaction():
                back = await repo.restore_folder(
                    conn, owner_id, folder.id, parent_id, name
                )
        except UniqueViolation:
            continue
        if back is None:
            raise FolderNotFoundError
        return back
    raise NameTakenError


async def _is_live(conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID) -> bool:
    folder = await repo.get_folder(conn, owner_id, folder_id, repo.Lock.SHARE)
    return folder is not None


def _restored_names(name: str, max_length: int) -> Iterator[str]:
    """The name; then, while that is taken, with a suffix that fits."""
    yield name
    for number in range(1, MAX_RESTORE_TRIES):
        suffix = RESTORED if number == 1 else f"{RESTORED[:-1]} {number})"
        yield name[: max_length - len(suffix)].rstrip() + suffix


async def tree(conn: Conn, owner_id: uuid.UUID) -> Tree:
    """All of one's folders and notes, nested and sorted by name."""
    folders = await repo.all_folders(conn, owner_id)
    notes = await repo.all_notes(conn, owner_id)
    counts = await repo.tag_counts(conn, owner_id, limit=MAX_TAGS_SHOWN)
    starred = await repo.favourites(conn, owner_id)
    return build_tree(folders, notes, counts, starred)


def build_tree(
    folders: list[Folder],
    notes: list[NoteSummary],
    counts: Iterable[TagCount] = (),
    favourites: Iterable[NoteSummary] = (),
) -> Tree:
    children = _children(folders)
    notes_in: dict[uuid.UUID | None, list[NoteSummary]] = {}
    for note in notes:
        notes_in.setdefault(note.folder_id, []).append(note)

    def node(folder: Folder) -> FolderNode:
        return FolderNode(
            folder=folder,
            folders=tuple(node(child) for child in children.get(folder.id, [])),
            notes=tuple(notes_in.get(folder.id, [])),
        )

    return Tree(
        folders=tuple(node(f) for f in children.get(None, [])),
        notes=tuple(notes_in.get(None, [])),
        tags=tuple(counts),
        favourites=tuple(favourites),
    )


# --- links that follow a rename or move --------------------------------------------


@dataclass(frozen=True, slots=True)
class _LinksInto:
    """Before a change: the notes it moves or renames, and who links to them."""

    before: Resolver
    moving: frozenset[uuid.UUID]
    sources: dict[uuid.UUID, uuid.UUID | None]  # a linking note: its folder


async def _links_into(
    conn: Conn,
    owner_id: uuid.UUID,
    moving: Callable[[Resolver], Iterable[uuid.UUID]],
) -> _LinksInto:
    before = Resolver(await tree(conn, owner_id))
    notes = frozenset(moving(before))
    keys = sorted({key for note in notes for key in before.keys(note)})
    rows = (
        await repo.linking_notes(conn, owner_id, keys, limit=MAX_LINK_ROWS)
        if keys
        else []
    )
    sources: dict[uuid.UUID, uuid.UUID | None] = {}
    for source, target in rows:
        named = before.resolve(target, source.folder_id).note_id
        if named in notes and named != source.id and len(sources) < MAX_RELINKED:
            sources[source.id] = source.folder_id
    return _LinksInto(before, notes, sources)


async def _relink(
    conn: Conn, owner_id: uuid.UUID, plan: _LinksInto
) -> tuple[uuid.UUID, ...]:
    """After the change: each link to a moved or renamed note that no longer
    names it is written as it should be now. A note's links to itself stay:
    its text may be open in an editor that would save over them."""
    if not plan.sources:
        return ()
    after = Resolver(await tree(conn, owner_id))
    relinked: list[uuid.UUID] = []
    # In a fixed order: two changes at once lock the notes alike, no deadlock.
    for source_id in sorted(plan.sources):
        note = await repo.get_note_for_update(conn, owner_id, source_id)
        if note is None:
            continue
        new_name = _new_name(plan, after, note, plan.sources[source_id])
        body = links.rewrite(note.body, markdown.code_lines(note.body), new_name)
        # Too long: the note keeps its text; its links show as missing.
        if body == note.body or len(body) > MAX_BODY_LENGTH:
            continue
        await _keep_version(conn, owner_id, note, always=True)
        await repo.set_body(conn, owner_id, note.id, body)
        await repo.replace_links(conn, owner_id, note.id, markdown.link_targets(body))
        await _audit(conn, "notes.links_updated", owner_id, "note", note.id)
        relinked.append(note.id)
    return tuple(relinked)


def _new_name(
    plan: _LinksInto, after: Resolver, note: Note, folder_before: uuid.UUID | None
) -> links.NewName:
    """For one linking note: links to what moved, as they are to be written."""

    def new_name(key: str) -> str | None:
        named = plan.before.resolve(key, folder_before).note_id
        if named is None or named == note.id or named not in plan.moving:
            return None
        if after.resolve(key, note.folder_id).note_id == named:
            return None  # it still works: left as written
        return after.link_to(named, note.folder_id)

    return new_name


# --- helpers ---------------------------------------------------------------------


async def _live_folder(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID, lock: repo.Lock
) -> Folder:
    folder = await repo.get_folder(conn, owner_id, folder_id, lock)
    if folder is None:
        raise FolderNotFoundError
    return folder


async def _why_note_unchanged(
    conn: Conn, owner_id: uuid.UUID, note_id: uuid.UUID
) -> NoteNotFoundError | NoteConflictError:
    current = await repo.get_note(conn, owner_id, note_id)
    if current is None:
        return NoteNotFoundError()
    return NoteConflictError(current)


async def _why_folder_unchanged(
    conn: Conn, owner_id: uuid.UUID, folder_id: uuid.UUID
) -> FolderNotFoundError | FolderConflictError:
    current = await repo.get_folder(conn, owner_id, folder_id)
    if current is None:
        return FolderNotFoundError()
    return FolderConflictError(current)


@asynccontextmanager
async def _unique_name(conn: Conn) -> AsyncIterator[None]:
    # A savepoint: the failed statement must not abort the whole transaction.
    # Only inside a transaction: on an idle connection conn.transaction()
    # starts one of its own and commits it at the end of this block, before
    # the audit event. So every function that changes something opens one.
    try:
        async with conn.transaction():
            yield
    except UniqueViolation:
        raise NameTakenError from None


def _parents(folders: list[Folder]) -> dict[uuid.UUID, uuid.UUID | None]:
    return {f.id: f.parent_id for f in folders}


def _children(folders: list[Folder]) -> dict[uuid.UUID | None, list[Folder]]:
    children: dict[uuid.UUID | None, list[Folder]] = {}
    for folder in folders:  # already sorted by name
        children.setdefault(folder.parent_id, []).append(folder)
    return children


def _ancestors(
    parents: Mapping[uuid.UUID, uuid.UUID | None], folder_id: uuid.UUID
) -> list[uuid.UUID]:
    """The folder itself and every folder above it."""
    chain: list[uuid.UUID] = []
    current: uuid.UUID | None = folder_id
    # Bounded: a loop in the data (which the rules prevent) cannot hang us.
    while current is not None and len(chain) <= MAX_FOLDERS:
        chain.append(current)
        current = parents.get(current)
    return chain


def _depth(parents: Mapping[uuid.UUID, uuid.UUID | None], folder_id: uuid.UUID) -> int:
    return len(_ancestors(parents, folder_id))


def _under(
    children: Mapping[uuid.UUID | None, list[Folder]], folder_id: uuid.UUID
) -> list[uuid.UUID]:
    """The folder itself and every folder in it, however deep."""
    found = [folder_id]
    for child in children.get(folder_id, []):
        found += _under(children, child.id)
    return found


def _height(
    children: Mapping[uuid.UUID | None, list[Folder]], folder_id: uuid.UUID
) -> int:
    below = children.get(folder_id, [])
    return 1 + max((_height(children, child.id) for child in below), default=0)


def _check_page(limit: int, offset: int) -> None:
    if not 1 <= limit <= MAX_PAGE_SIZE or offset < 0:
        raise InvalidNoteError("invalid page")


def _check_name(value: str, max_length: int) -> str:
    value = value.strip()
    if not value:
        raise InvalidNoteError("a name is required")
    if len(value) > max_length:
        raise InvalidNoteError(f"a name is at most {max_length} characters")
    if _CONTROL.search(value) or _NAME_FORBIDDEN.search(value):
        raise InvalidNoteError("a name is one line without [ ] # ^ | \\ /")
    return value


def _check_title(title: str) -> str:
    return _check_name(title, MAX_TITLE_LENGTH)


def _check_body(body: str) -> str:
    # A textarea sends \r\n; stored as \n, the same from every client.
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    if len(body) > MAX_BODY_LENGTH:
        raise InvalidNoteError(f"the text is longer than {MAX_BODY_LENGTH} characters")
    if _BODY_FORBIDDEN.search(body):
        raise InvalidNoteError("the text contains control characters")
    return body


async def _audit(
    conn: Conn,
    action: str,
    owner_id: uuid.UUID,
    target_type: str,
    target_id: uuid.UUID,
) -> None:
    # Only the id: a title, name or text is personal data and stays out.
    await record(
        conn,
        AuditEvent(
            action=action,
            outcome=Outcome.SUCCESS,
            actor_id=owner_id,
            target_type=target_type,
            target_id=str(target_id),
        ),
    )
