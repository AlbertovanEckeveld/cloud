"""Identity types shared by service.py and repo.py; no logic here."""

import uuid
from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


@dataclass(frozen=True, slots=True)
class User:
    id: uuid.UUID
    username: str
    display_name: str
    email: str | None
    status: Status
    is_platform_admin: bool


@dataclass(frozen=True, slots=True)
class Organization:
    id: uuid.UUID
    slug: str
    name: str


@dataclass(frozen=True, slots=True)
class TotpCredential:
    secret_ciphertext: bytes
    confirmed: bool
    last_used_step: int | None
