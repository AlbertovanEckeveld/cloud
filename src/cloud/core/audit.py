"""Records audit events: security-relevant actions, kept for one year.

Pass the connection of the action itself, so the event is committed or
rolled back together with it: no change without its event, and no event for
a change that never happened.
"""

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from cloud.core.logging import current_request_id

# "<module>.<what_happened>", e.g. identity.login_failed. The database checks
# the same pattern.
ACTION = re.compile(r"[a-z][a-z_]*(\.[a-z][a-z_]*)+")
MAX_ACTION_LENGTH = 100
MAX_DETAILS_BYTES = 2048
# Defense in depth: keys like these suggest a secret is about to be stored.
SECRET_HINTS = ("password", "secret", "token")

type DetailValue = str | int | float | bool | None


class AuditError(Exception):
    """The event is malformed or could leak sensitive data."""


class Outcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"  # wrong password, code or passkey
    DENIED = "denied"  # authenticated, but the rights do not allow it


@dataclass(frozen=True, slots=True)
class AuditEvent:
    action: str
    outcome: Outcome
    actor_id: uuid.UUID | None = None
    target_type: str | None = None
    target_id: str | None = None
    ip: IPv4Address | IPv6Address | None = None
    details: Mapping[str, DetailValue] = field(default_factory=dict)


async def record(conn: AsyncConnection[TupleRow], event: AuditEvent) -> uuid.UUID:
    """Insert the event on `conn`; the caller's transaction decides its fate."""
    _check_action(event.action)
    _check_details(event.details)
    event_id = uuid.uuid7()
    await conn.execute(
        "INSERT INTO audit_events (id, actor_id, action, outcome, target_type,"
        " target_id, request_id, ip, details, created_at, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())",
        [
            event_id,
            event.actor_id,
            event.action,
            event.outcome.value,
            event.target_type,
            event.target_id,
            current_request_id.get(),
            event.ip,
            Jsonb(dict(event.details)),
        ],
    )
    return event_id


def _check_action(action: str) -> None:
    if len(action) > MAX_ACTION_LENGTH or not ACTION.fullmatch(action):
        raise AuditError("action must look like module.what_happened")


def _check_details(details: Mapping[str, DetailValue]) -> None:
    for key, value in details.items():
        if any(hint in key.lower() for hint in SECRET_HINTS):
            raise AuditError("details must not hold secrets")
        if not isinstance(value, str | int | float | bool | None):
            raise AuditError("details values must be flat scalars")
    if len(json.dumps(dict(details))) > MAX_DETAILS_BYTES:
        raise AuditError("details are too large")


async def purge_old_events(conn: AsyncConnection[TupleRow]) -> None:
    """Delete what is older than the retention period (one year).

    The same interval as the append_only trigger (migration 002), which
    refuses to delete anything younger.
    """
    await conn.execute(
        "DELETE FROM audit_events WHERE created_at < now() - interval '1 year'"
    )
