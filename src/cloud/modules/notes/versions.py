"""The difference between two texts of a note, line by line (N6a).

Pure: no database, no HTML. The template escapes the text, as any other.
"""

import difflib
from dataclasses import dataclass
from typing import Literal

# Lines around a change that are shown; the rest is a gap.
CONTEXT = 3
# difflib grows faster than the text: a note longer than this (in lines) is
# not compared, its text is only shown.
MAX_DIFF_LINES = 2000


@dataclass(frozen=True, slots=True)
class Line:
    kind: Literal["same", "removed", "added", "gap"]
    text: str


def diff(old: str, new: str) -> list[Line] | None:
    """From `old` to `new`; [] when they are the same, None when too long."""
    before, after = _lines(old), _lines(new)
    if len(before) > MAX_DIFF_LINES or len(after) > MAX_DIFF_LINES:
        return None
    if before == after:
        return []
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    lines: list[Line] = []
    end = 0  # in `before`: where the last group ended
    for group in matcher.get_grouped_opcodes(CONTEXT):
        if group[0][1] > end:
            lines.append(Line("gap", ""))
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [Line("same", text) for text in before[i1:i2]]
                continue
            lines += [Line("removed", text) for text in before[i1:i2]]
            lines += [Line("added", text) for text in after[j1:j2]]
        end = group[-1][2]
    if end < len(before):
        lines.append(Line("gap", ""))
    return lines


def _lines(text: str) -> list[str]:
    # An empty text has no lines, not one empty line.
    return text.split("\n") if text else []
