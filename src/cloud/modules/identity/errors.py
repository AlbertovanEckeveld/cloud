"""Errors of the identity rules, shared by all its parts."""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

type Conn = AsyncConnection[TupleRow]


class IdentityError(Exception):
    """Base class; messages are safe to show to the actor."""


class NotAllowedError(IdentityError):
    pass


class InvalidInputError(IdentityError):
    pass


class UnknownUserError(InvalidInputError):
    def __init__(self) -> None:
        super().__init__("user does not exist")


class UnknownOrganizationError(IdentityError):
    """Not found, or the actor is not a member: the same answer for both.

    `organization_id` is set when it does exist, so the caller can audit the
    attempt; it must never decide what the actor is shown.
    """

    def __init__(self, organization_id: uuid.UUID | None = None) -> None:
        super().__init__("organization does not exist")
        self.organization_id = organization_id


class LastOwnerError(NotAllowedError):
    """A rule rather than a missing right: say why, instead of refusing."""

    def __init__(self) -> None:
        super().__init__("the last owner cannot be removed or demoted")


class ConflictError(IdentityError):
    pass


class ChallengeExpiredError(IdentityError):
    """The step after the password is unknown, used or expired: start over."""

    def __init__(self) -> None:
        super().__init__("log in again")


class TooManyAttemptsError(IdentityError):
    """Login refused without checking the password; try again later."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many failed logins, try again later")
        self.retry_after = retry_after  # whole seconds, at least 1
