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
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from cloud.modules.notes.models import FolderNode, NoteSummary, Tree

MAX_TARGET_LENGTH = 400  # as note_links allows; longer is no link
MAX_LINKS = 500  # a bound on what one save stores
MAX_WRITTEN_LENGTH = 1000  # what is between [[ and ]], alias included

# One line, without brackets; the alias (group 2) may be empty. Bounded, so
# a long line of [[ is never searched far. Not after "!": ![[name]] is an
# attachment (N5b), never a link to a note.
WIKILINK = re.compile(r"(?<!!)\[\[([^\[\]|\n]{1,1000})(?:\|([^\[\]\n]{0,1000}))?\]\]")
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


# For each key, what a link with it is to be written as now; None: as it is.
type NewName = Callable[[str], str | None]


def rewrite(body: str, code_lines: set[int], new_name: NewName) -> str:
    """The text with links renamed; heading, block and alias stay.

    Lines in `code_lines` (counted from 0) are code: never changed.
    """
    lines = body.split("\n")
    for number, line in enumerate(lines):
        if number not in code_lines and "[[" in line:
            lines[number] = WIKILINK.sub(lambda found: _renamed(found, new_name), line)
    return "\n".join(lines)


def _renamed(found: re.Match[str], new_name: NewName) -> str:
    written, alias = found.group(1), found.group(2)
    key = normalize(written)
    name = None if key is None else new_name(key)
    if name is None:
        return found.group(0)
    anchor = written[len(_ANCHOR.split(written, maxsplit=1)[0]) :]  # "#Kop" or ""
    return f"[[{name}{anchor}{'' if alias is None else '|' + alias}]]"


class Resolver:
    """Finds notes in one user's tree; built once per page."""

    def __init__(self, tree: Tree) -> None:
        self._by_title: dict[str, list[tuple[uuid.UUID, uuid.UUID | None]]] = {}
        self._by_path: dict[str, list[uuid.UUID]] = {}
        self._folders: dict[str, list[uuid.UUID]] = {}
        self._keys: dict[uuid.UUID, tuple[str, ...]] = {}
        self._names: dict[uuid.UUID, tuple[str, str]] = {}  # title, path
        self._under: dict[uuid.UUID, list[uuid.UUID]] = {}
        self._add(tree.folders, tree.notes, ())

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

    def link_to(self, note_id: uuid.UUID, from_folder: uuid.UUID | None) -> str | None:
        """The shortest link to a note, from `from_folder`: its title if
        that names it, else its path. None if there is no such note."""
        names = self._names.get(note_id)
        if names is None:
            return None
        for name in names:
            if self.resolve(name.lower(), from_folder).note_id == note_id:
                return name
        return None

    def notes_under(self, folder_id: uuid.UUID) -> tuple[uuid.UUID, ...]:
        """Every note in a folder, or in a folder below it."""
        return tuple(self._under.get(folder_id, ()))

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
        above: tuple[FolderNode, ...],  # the top first
    ) -> None:
        folder_id = above[-1].folder.id if above else None
        prefix = "".join(node.folder.name + "/" for node in above)
        for note in notes:
            title, path = note.title.lower(), (prefix + note.title).lower()
            self._by_title.setdefault(title, []).append((note.id, folder_id))
            self._by_path.setdefault(path, []).append(note.id)
            self._keys[note.id] = (title,) if path == title else (title, path)
            self._names[note.id] = (note.title, prefix + note.title)
            for node in above:
                self._under.setdefault(node.folder.id, []).append(note.id)
        for node in folders:
            path = (prefix + node.folder.name).lower()
            self._folders.setdefault(path, []).append(node.folder.id)
            self._add(node.folders, node.notes, (*above, node))
