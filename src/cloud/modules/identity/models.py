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
class Group:
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str


@dataclass(frozen=True, slots=True)
class Member:
    """One member of an organization, as the member list shows them."""

    user_id: uuid.UUID
    username: str
    display_name: str
    role: Role


class ClientType(StrEnum):
    PUBLIC = "public"  # a browser or mobile app: no secret, PKCE only
    CONFIDENTIAL = "confidential"  # a server that can keep a secret


@dataclass(frozen=True, slots=True)
class OAuthClient:
    id: uuid.UUID
    client_id: str
    name: str
    client_type: ClientType
    redirect_uris: tuple[str, ...]
    scopes: frozenset[str]
    first_party: bool
    # Who may log in: None for every account, or the members of this
    # organization with at least this role. Both set or both None.
    organization_id: uuid.UUID | None
    minimum_role: Role | None
    # And, optionally, membership of this group of that organization.
    required_group_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class AppAccess:
    """An app with access to a user's account: live refresh families, a
    remembered consent, or both."""

    client_id: uuid.UUID
    client_name: str
    scope: frozenset[str]  # of all its families and its consent together
    devices: int  # live families: one per login with offline_access
    since: datetime
    last_used: datetime | None  # None: no live family, only a consent
    consent_until: datetime | None  # None: nothing remembered


@dataclass(frozen=True, slots=True)
class NewAuthorizationCode:
    """What /authorize hands out; the code itself is only its hash in the DB."""

    code: str  # for the redirect only: never log or store it
    client_id: uuid.UUID
    user_id: uuid.UUID
    redirect_uri: str
    scope: str
    nonce: str
    code_challenge: str
    auth_time: datetime


@dataclass(frozen=True, slots=True)
class AuthorizationCode:
    """A code taken from the database at /token: what it was bound to."""

    client_id: uuid.UUID
    user_id: uuid.UUID
    redirect_uri: str
    scope: str
    nonce: str
    code_challenge: str
    auth_time: datetime


@dataclass(frozen=True, slots=True)
class AccessToken:
    """A live access token, found by its hash: who it is for, and what for."""

    client_id: uuid.UUID
    user_id: uuid.UUID
    scope: str


@dataclass(frozen=True, slots=True)
class NewAccessToken:
    """What /token hands out; the token itself is only its hash in the DB."""

    token: str  # for the response only: never log or store it
    client_id: uuid.UUID
    user_id: uuid.UUID
    scope: str
    family_id: uuid.UUID | None = None  # set if it came with a refresh token


@dataclass(frozen=True, slots=True)
class RefreshToken:
    """A refresh token found by its hash, with what its family was granted."""

    family_id: uuid.UUID
    client_id: uuid.UUID
    user_id: uuid.UUID
    scope: str
    auth_time: datetime


@dataclass(frozen=True, slots=True)
class RefreshTokenUse:
    """A presented refresh token: used before (leaked), and usable now."""

    token: RefreshToken
    reused: bool
    live: bool


@dataclass(frozen=True, slots=True)
class NewRefreshToken:
    """What /token hands out next to the access token; only its hash is kept."""

    token: str  # for the response only: never log or store it
    family_id: uuid.UUID
    new_family: bool  # True: the first of a family, from an authorization code
    client_id: uuid.UUID
    user_id: uuid.UUID
    scope: str
    auth_time: datetime


@dataclass(frozen=True, slots=True)
class GroupWithMembers:
    """A group as the organization page shows it."""

    group: Group
    members: tuple[Member, ...]
