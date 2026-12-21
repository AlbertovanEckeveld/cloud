import ipaddress
import uuid
from dataclasses import replace

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import (
    AuditError,
    AuditEvent,
    Outcome,
    purge_old_events,
    record,
)
from cloud.core.config import Secret
from cloud.core.logging import current_request_id

type Conn = AsyncConnection[TupleRow]


BASE = AuditEvent(action="identity.login_failed", outcome=Outcome.FAILURE)


async def count_events(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM audit_events")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


# --- record ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_records_an_event_with_all_fields(db: Conn) -> None:
    actor = uuid.uuid7()
    token = current_request_id.set("req-123")
    try:
        event_id = await record(
            db,
            replace(
                BASE,
                actor_id=actor,
                target_type="user",
                target_id="42",
                ip=ipaddress.ip_address("192.0.2.7"),
                details={"reason": "bad_password", "attempt": 3},
            ),
        )
    finally:
        current_request_id.reset(token)

    cursor = await db.execute(
        "SELECT actor_id, action, outcome, target_type, target_id, request_id,"
        " host(ip), details, created_at IS NOT NULL FROM audit_events WHERE id = %s",
        [event_id],
    )
    assert await cursor.fetchone() == (
        actor,
        "identity.login_failed",
        "failure",
        "user",
        "42",
        "req-123",
        "192.0.2.7",
        {"reason": "bad_password", "attempt": 3},
        True,
    )


@pytest.mark.asyncio
async def test_event_ids_are_uuid7(db: Conn) -> None:
    event_id = await record(db, BASE)

    assert event_id.version == 7


@pytest.mark.parametrize(
    "action",
    ["Login", "identity", "identity.", ".login", "identity.login-failed", "a" * 101],
)
@pytest.mark.asyncio
async def test_rejects_malformed_action_names(db: Conn, action: str) -> None:
    with pytest.raises(AuditError, match="action"):
        await record(db, replace(BASE, action=action))


@pytest.mark.parametrize("key", ["password", "new_password", "client_secret", "Token"])
@pytest.mark.asyncio
async def test_rejects_details_keys_that_suggest_secrets(db: Conn, key: str) -> None:
    with pytest.raises(AuditError, match="details"):
        await record(db, replace(BASE, details={key: "x"}))


@pytest.mark.asyncio
async def test_rejects_nested_details(db: Conn) -> None:
    # Only flat scalars: nested structures invite dumping whole objects. The
    # type already forbids this; the runtime check covers untyped callers.
    nested = {"user": {"email": "a@example.org"}}
    with pytest.raises(AuditError, match="details"):
        await record(db, replace(BASE, details=nested))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_rejects_oversized_details(db: Conn) -> None:
    with pytest.raises(AuditError, match="details"):
        await record(db, replace(BASE, details={"note": "x" * 3000}))


# --- the database guards the table too (defense in depth) -----------------


@pytest.mark.asyncio
async def test_database_rejects_a_malformed_action(db: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.execute(
            "INSERT INTO audit_events (id, action, outcome, created_at, updated_at)"
            " VALUES (%s, 'Not Valid', 'success', now(), now())",
            [uuid.uuid7()],
        )


@pytest.mark.asyncio
async def test_every_outcome_can_be_stored(db: Conn) -> None:
    for outcome in Outcome:
        await record(db, replace(BASE, outcome=outcome))


@pytest.mark.asyncio
async def test_database_rejects_an_unknown_outcome(db: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.execute(
            "INSERT INTO audit_events (id, action, outcome, created_at, updated_at)"
            " VALUES (%s, 'identity.login', 'maybe', now(), now())",
            [uuid.uuid7()],
        )


@pytest.mark.asyncio
async def test_events_cannot_be_updated(db: Conn) -> None:
    event_id = await record(db, BASE)

    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        await db.execute(
            "UPDATE audit_events SET outcome = 'success' WHERE id = %s", [event_id]
        )


@pytest.mark.asyncio
async def test_recent_events_cannot_be_deleted(db: Conn) -> None:
    event_id = await record(db, BASE)

    with pytest.raises(psycopg.errors.RaiseException, match="one year"):
        await db.execute("DELETE FROM audit_events WHERE id = %s", [event_id])


@pytest.mark.asyncio
async def test_the_table_cannot_be_truncated(db: Conn) -> None:
    # TRUNCATE skips row triggers, so it needs its own guard.
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        await db.execute("TRUNCATE audit_events")


@pytest.mark.asyncio
async def test_events_older_than_a_year_can_be_deleted(db: Conn) -> None:
    # The timestamps trigger always sets created_at to now(); switch it off
    # (inside this rolled-back transaction) to plant an old event.
    await db.execute("ALTER TABLE audit_events DISABLE TRIGGER timestamps")
    old_id = uuid.uuid7()
    await db.execute(
        "INSERT INTO audit_events (id, action, outcome, created_at, updated_at)"
        " VALUES (%s, 'identity.login', 'success',"
        " now() - interval '366 days', now() - interval '366 days')",
        [old_id],
    )
    await db.execute("ALTER TABLE audit_events ENABLE TRIGGER timestamps")

    await db.execute("DELETE FROM audit_events WHERE id = %s", [old_id])

    cursor = await db.execute(
        "SELECT count(*) FROM audit_events WHERE id = %s", [old_id]
    )
    assert await cursor.fetchone() == (0,)


# --- same transaction as the action ---------------------------------------


@pytest.mark.asyncio
async def test_a_rolled_back_action_leaves_no_audit_event(
    migrated_database: Secret,
) -> None:
    # The event belongs to the action: no audit record of something that
    # never happened, and no change without its audit record.
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        before = await count_events(conn)
        await record(conn, BASE)
        await conn.rollback()

        assert await count_events(conn) == before


@pytest.mark.asyncio
async def test_the_purge_removes_only_events_older_than_a_year(db: Conn) -> None:
    await db.execute("ALTER TABLE audit_events DISABLE TRIGGER timestamps")
    old, recent = uuid.uuid7(), uuid.uuid7()
    for event_id, age in ((old, "366 days"), (recent, "364 days")):
        await db.execute(
            "INSERT INTO audit_events (id, action, outcome, created_at, updated_at)"
            " VALUES (%s, 'identity.login', 'success',"
            " now() - %s::interval, now() - %s::interval)",
            [event_id, age, age],
        )
    await db.execute("ALTER TABLE audit_events ENABLE TRIGGER timestamps")

    await purge_old_events(db)

    cursor = await db.execute(
        "SELECT id FROM audit_events WHERE id = ANY(%s)", [[old, recent]]
    )
    assert await cursor.fetchall() == [(recent,)]
