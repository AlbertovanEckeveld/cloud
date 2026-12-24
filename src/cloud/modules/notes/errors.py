"""What can go wrong with notes and folders; routes turn these into answers."""

from cloud.modules.notes.models import Folder, Note


class InvalidNoteError(Exception):
    """A title, name, text, search or page is not acceptable."""


class NoteNotFoundError(Exception):
    """Missing, deleted, or someone else's: deliberately the same answer."""


class FolderNotFoundError(Exception):
    """Missing, deleted, or someone else's: deliberately the same answer."""


class NameTakenError(Exception):
    """A note with this title, or a folder with this name, is already there."""


class InvalidMoveError(Exception):
    """A folder cannot go into itself or a folder inside it, or this deep."""


class LimitReachedError(Exception):
    """The user has the maximum number of notes or folders."""


class FavouritesChangedError(Exception):
    """An order of favourites that are not (or no longer) exactly one's own."""


class NoteConflictError(Exception):
    """The note changed since the revision the change started from."""

    def __init__(self, current: Note) -> None:
        super().__init__("the note changed in the meantime")
        self.current = current


class FolderConflictError(Exception):
    """The folder changed since the revision the change started from."""

    def __init__(self, current: Folder) -> None:
        super().__init__("the folder changed in the meantime")
        self.current = current


class AttachmentTooLargeError(Exception):
    """Larger than one file may be, or than one's room for attachments."""
