"""What an attachment is, and what it may be called (ADR-0006, N5).

The type comes from the file's first bytes, never from its name or from what
the upload says: only these four image formats are shown inline, anything
else is only ever downloaded. A name is only shown, never used as a path:
the object's key is a UUID the server chose (ADR-0005).
"""

import re
import unicodedata

MAX_NAME_LENGTH = 200
SNIFF_BYTES = 16
DOWNLOAD = "application/octet-stream"
IMAGES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
# Longer than this after the last dot: not an extension worth keeping.
MAX_EXTENSION = 16

_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
# The characters of ![[name]] (N5b) and of a heading or block in a link.
_SYNTAX = re.compile(r"[\[\]#^|]")


def content_type(head: bytes) -> str:
    """One of IMAGES if the first bytes say so, else DOWNLOAD."""
    for signature, kind in _SIGNATURES:
        if head.startswith(signature):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return DOWNLOAD


def clean_name(written: str) -> str | None:
    """The file name to show, or None if nothing usable is left."""
    # Only what follows the last separator: a browser may send a whole path.
    name = re.split(r"[\\/]", written)[-1]
    # Control and format characters out: a right-to-left override would
    # show "foto\u202egnp.exe" as "fotoexe.png".
    name = "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cf"))
    name = _SYNTAX.sub("-", name).strip()
    if name in ("", ".", ".."):
        return None
    if len(name) > MAX_NAME_LENGTH:
        stem, extension = _split(name)
        name = stem[: MAX_NAME_LENGTH - len(extension)].rstrip() + extension
    return name


def numbered(name: str, number: int) -> str:
    """The name with a number before its extension: "schets (2).png"."""
    stem, extension = _split(name)
    suffix = f" ({number})"
    room = MAX_NAME_LENGTH - len(suffix) - len(extension)
    return stem[:room].rstrip() + suffix + extension


def _split(name: str) -> tuple[str, str]:
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or len(extension) > MAX_EXTENSION:
        return name, ""  # ".env" is a name, not an extension
    return stem, "." + extension
