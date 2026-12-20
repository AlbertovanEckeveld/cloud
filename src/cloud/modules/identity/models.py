"""Identity types shared by service.py and repo.py; no logic here."""

import uuid
from dataclasses import dataclass
from datetime import datetime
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
class Membership:
    """One organization a user belongs to, and their role there."""

    organization: Organization
    role: Role


@dataclass(frozen=True, slots=True)
class TotpCredential:
    secret_ciphertext: bytes
    confirmed: bool
    last_used_step: int | None


@dataclass(frozen=True, slots=True)
class Passkey:
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None


@dataclass(frozen=True, slots=True)
class PasskeyCredential:
    """What a login needs to check a passkey's signature."""

    id: uuid.UUID
    user_id: uuid.UUID
    public_key: bytes
    sign_count: int


@dataclass(frozen=True, slots=True)
class Member:
    """One member of an organization, as the member list shows them."""

    user_id: uuid.UUID
    username: str
    display_name: str
    role: Role
