"""Notes types shared by the service and the repo; no logic here."""

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Note:
    id: uuid.UUID
    folder_id: uuid.UUID | None  # None: at the top
    title: str
    body: str
    # Set by the database on every change; a change names the revision it
    # started from, so it can never overwrite one it did not see.
    revision: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class NoteSummary:
    """A line in a list or the tree: without the body, which can be long."""

    id: uuid.UUID
    folder_id: uuid.UUID | None
    title: str
    revision: int  # for a change from the tree: rename, move, delete
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Changed[T]:
    """A note or folder after a rename or move, and the other notes whose
    [[links]] to it that change rewrote (ADR-0006)."""

    item: T
    relinked: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class Folder:
    id: uuid.UUID
    parent_id: uuid.UUID | None  # None: at the top
    name: str
    revision: int


@dataclass(frozen=True, slots=True)
class FolderNode:
    folder: Folder
    folders: tuple[FolderNode, ...]
    notes: tuple[NoteSummary, ...]


@dataclass(frozen=True, slots=True)
class TagCount:
    tag: str  # in lower case: "idee" or "idee/later"
    notes: int  # how many of one's notes have it


@dataclass(frozen=True, slots=True)
class Tree:
    """All of one user's folders and notes, sorted by name; and the tags in
    them and the favourites, which the side shows with the tree."""

    folders: tuple[FolderNode, ...]
    notes: tuple[NoteSummary, ...]  # those at the top
    tags: tuple[TagCount, ...] = ()  # by tag
    favourites: tuple[NoteSummary, ...] = ()  # in their own order


@dataclass(frozen=True, slots=True)
class Trashed:
    """A note or folder in the trash, without its text."""

    id: uuid.UUID
    parent_id: uuid.UUID | None  # its folder, or the folder above it
    name: str  # a note's title, a folder's name
    batch: uuid.UUID  # what went in with it
    trashed_at: datetime
    is_folder: bool


@dataclass(frozen=True, slots=True)
class TrashBatch:
    """What went into the trash together, shown as what was on top of it."""

    id: uuid.UUID
    item_id: uuid.UUID
    name: str
    is_folder: bool
    notes: int  # in it besides, for a folder
    folders: int
    trashed_at: datetime
    expires_at: datetime  # when the daily clean-up empties it for good


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file of a note (N5); its content is an object under `id`."""

    id: uuid.UUID
    note_id: uuid.UUID
    name: str
    content_type: str  # found in its first bytes (attachments.py)
    size: int
    sha256: str  # hex; lets a client check what it synced (ADR-0002)
    revision: int


@dataclass(frozen=True, slots=True)
class VersionSummary:
    """A line in the list of versions: without the text."""

    id: uuid.UUID
    saved_at: datetime  # when this text was saved


@dataclass(frozen=True, slots=True)
class NoteVersion:
    """A note's text as it was (N6a)."""

    id: uuid.UUID
    note_id: uuid.UUID
    body: str
    saved_at: datetime


@dataclass(frozen=True, slots=True)
class Graph:
    """One's notes and the [[links]] between them (N6d)."""

    notes: tuple[NoteSummary, ...]
    links: tuple[tuple[uuid.UUID, uuid.UUID], ...]  # from, to: both in notes
    more: bool  # notes were left out (MAX_GRAPH_NOTES)
