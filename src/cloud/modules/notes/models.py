"""Notes types shared by the service and the repo; no logic here."""

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Note:
    id: uuid.UUID
    title: str
    body: str
    # Set by the database on every change; a change names the revision it
    # started from, so it can never overwrite one it did not see.
    revision: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class NoteSummary:
    """A line in the list: without the body, which can be long."""

    id: uuid.UUID
    title: str
    updated_at: datetime
