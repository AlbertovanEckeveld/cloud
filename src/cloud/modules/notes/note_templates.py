"""Filling in a template (ADR-0006, N6b): a few words in double braces
become the new note's title, the date or the time.

Plain text replacement, nothing more: a template never runs anything, and
what is filled in is not filled in again.
"""

import re
from datetime import datetime

FOLDER = "Sjablonen"  # the top folder whose notes are templates

_FIELD = re.compile(r"\{\{(titel|datum|tijd)\}\}")


def fill(text: str, *, title: str, now: datetime) -> str:
    values = {
        "titel": title,
        "datum": now.strftime("%Y-%m-%d"),
        "tijd": now.strftime("%H:%M"),
    }
    # One pass: a value that itself says {{datum}} stays as it is.
    return _FIELD.sub(lambda found: values[found.group(1)], text)
