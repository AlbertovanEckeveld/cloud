"""[[Links]] between notes: which note a link names (ADR-0006).

A link is stored as written (normalized), not as an id: it names a title
or a path, so it keeps working, or keeps waiting, whatever happens to the
note it names. Which note that is, is decided when it is shown:

- [[Map/Titel]]: exactly that path from the top;
- [[Titel]]: the note of that title in the link's own folder; else the only
  one of that title anywhere; with more than one, ambiguous.

Titles and names are compared in lower case, as their unique index does.
"""

import re
import uuid
from dataclasses import dataclass
from enum import StrEnum

from cloud.modules.notes.models import FolderNode, NoteSummary, Tree

MAX_TARGET_LENGTH = 400  # as note_links allows; longer is no link
MAX_LINKS = 500  # a bound on what one save stores
MAX_WRITTEN_LENGTH = 1000  # what is between [[ and ]], alias included

# A heading (#Kop) or block (^blok) inside the note still names the note.
_ANCHOR = re.compile(r"[#^]")
# What no title or folder name can hold: such a link can name nothing.
_NO_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\\]")


class Kind(StrEnum):
    FOUND = "found"
    MISSING = "missing"  # not there yet; can be made in `folder_id`
    UNREACHABLE = "unreachable"  # its folder is not there either
    AMBIGUOUS = "ambiguous"  # more than one note has that title


@dataclass(frozen=True, slots=True)
class Resolution:
    kind: Kind
    note_id: uuid.UUID | None = None  # when found
    folder_id: uuid.UUID | None = None  # where a missing note would go


def normalize(target: str) -> str | None:
    """The key a link is stored and found by, or None if it is no link."""
    target = _ANCHOR.split(target, maxsplit=1)[0]
    parts = [part.strip() for part in target.split("/")]
    if not all(parts) or _NO_NAME.search(target):
        return None
    key = "/".join(parts).lower()
    return key if len(key) <= MAX_TARGET_LENGTH else None


def title_of(target: str) -> str:
    """The title a missing note gets: the last part, as written."""
    return _ANCHOR.split(target, maxsplit=1)[0].split("/")[-1].strip()


class Resolver:
    """Finds notes in one user's tree; built once per page."""

    def __init__(self, tree: Tree) -> None:
        self._by_title: dict[str, list[tuple[uuid.UUID, uuid.UUID | None]]] = {}
        self._by_path: dict[str, list[uuid.UUID]] = {}
        self._folders: dict[str, list[uuid.UUID]] = {}
        self._keys: dict[uuid.UUID, tuple[str, ...]] = {}
        self._add(tree.folders, tree.notes, None, "")

    def resolve(self, key: str, from_folder: uuid.UUID | None) -> Resolution:
        """The note `key` names, seen from a note in `from_folder`."""
        if "/" in key:
            return self._resolve_path(key)
        found = self._by_title.get(key, [])
        here = [note for note, folder in found if folder == from_folder]
        if len(here) == 1:
            return Resolution(Kind.FOUND, note_id=here[0])
        if len(found) == 1:
            return Resolution(Kind.FOUND, note_id=found[0][0])
        if not found:
            return Resolution(Kind.MISSING, folder_id=from_folder)
        return Resolution(Kind.AMBIGUOUS)

    def keys(self, note_id: uuid.UUID) -> tuple[str, ...]:
        """Every key a link to this note could be stored by."""
        return self._keys.get(note_id, ())

    def _resolve_path(self, key: str) -> Resolution:
        found = self._by_path.get(key, [])
        if len(found) == 1:
            return Resolution(Kind.FOUND, note_id=found[0])
        if found:
            return Resolution(Kind.AMBIGUOUS)
        folders = self._folders.get(key.rpartition("/")[0], [])
        if len(folders) == 1:
            return Resolution(Kind.MISSING, folder_id=folders[0])
        return Resolution(Kind.UNREACHABLE)

    def _add(
        self,
        folders: tuple[FolderNode, ...],
        notes: tuple[NoteSummary, ...],
        folder_id: uuid.UUID | None,
        prefix: str,
    ) -> None:
        for note in notes:
            title = note.title.lower()
            path = prefix + title
            self._by_title.setdefault(title, []).append((note.id, folder_id))
            self._by_path.setdefault(path, []).append(note.id)
            self._keys[note.id] = (title,) if path == title else (title, path)
        for node in folders:
            path = prefix + node.folder.name.lower()
            self._folders.setdefault(path, []).append(node.folder.id)
            self._add(node.folders, node.notes, node.folder.id, path + "/")
