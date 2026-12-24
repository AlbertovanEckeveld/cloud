"""#Tags in the text of a note (ADR-0006, N4c).

A tag is a word after # at the start of a word: letters, digits, _ and -,
with / for a tag under a tag ("#idee/later" is also "#idee"). It holds at
least one letter, so "#123" is no tag. Tags are compared in lower case.
"""

import re

MAX_TAG_LENGTH = 100  # as note_tags allows; longer is text
MAX_TAGS = 100  # a bound on what one save stores, the tags above included

# Without the #. \w is a letter, digit or _ in any script. Bounded, so a
# long run of such characters is never searched far.
TAG = re.compile(r"[\w-]{1,100}(?:/[\w-]{1,100}){0,20}")
_LETTER = re.compile(r"[^\W\d_]")
# Right after a tag: then it was longer than TAG allows, and is no tag.
_MORE = re.compile(r"[\w-]|/[\w-]")


def normalize(written: str) -> str | None:
    """The tag as stored and asked for, or None if it is no tag."""
    tag = written.removeprefix("#")
    if len(tag) > MAX_TAG_LENGTH or not TAG.fullmatch(tag):
        return None
    return tag.lower() if _LETTER.search(tag) else None


def ends_at(text: str, pos: int) -> int | None:
    """Where the tag that starts at `pos` (after the #) ends, if it is one."""
    found = TAG.match(text, pos)
    if found is None or _MORE.match(text, found.end()):
        return None
    return found.end() if normalize(found.group()) else None


def with_parents(tag: str) -> list[str]:
    """The tag and those above it, each with a letter: "idee/later" is
    stored as "idee" and "idee/later"."""
    parts = tag.split("/")
    above = ("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    return [name for name in above if _LETTER.search(name)]
