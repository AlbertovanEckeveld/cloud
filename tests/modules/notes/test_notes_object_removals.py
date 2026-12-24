"""Objects without a row are removed (N5c-1): a queue in the database says
which, so the app never needs to list the bucket."""

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import StorageConfig
from cloud.core.storage import Bucket, Storage, StorageError
from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import AttachmentTooLargeError
from cloud.modules.notes.models import Attachment, Note
from identity_support import seed_user
from storage_support import chunks_of, storage_for_tests, storage_nowhere

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n" + secrets.token_bytes(500)


@pytest_asyncio.fixture
async def store(test_storage_config: StorageConfig) -> AsyncIterator[Storage]:
    yield storage_for_tests(test_storage_config)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture(autouse=True)
async def empty_queue(db: Conn) -> None:
    """Route tests commit, and leave keys here; this test's own transaction
    starts without them (and is rolled back after)."""
    await db.execute("DELETE FROM note_object_removals")


@pytest.fixture
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job takes what was queued now too: a test is one transaction, so
    now() does not move."""
    monkeypatch.setattr(service, "REMOVAL_DELAY", timedelta(0))


async def note(conn: Conn, owner: User, title: str = "Plan") -> Note:
    return await service.create_note(conn, owner.id, title=title, body="")


async def add(
    conn: Conn, store: Storage, owner: User, target: Note, name: str = "a.png"
) -> Attachment:
    return await service.add_attachment(
        conn, store, owner.id, target.id, name=name, chunks=chunks_of(PNG, 100)
    )


async def queued(conn: Conn) -> set[uuid.UUID]:
    cursor = await conn.execute("SELECT id FROM note_object_removals")
    return {r[0] for r in await cursor.fetchall()}


async def tombstone(conn: Conn, key: uuid.UUID) -> tuple[str, bool] | None:
    cursor = await conn.execute(
        "SELECT name, deleted_at IS NOT NULL FROM note_attachments WHERE id = %s",
        [key],
    )
    row = await cursor.fetchone()
    return None if row is None else (row[0], row[1])


async def old_trash(conn: Conn, batch: uuid.UUID) -> None:
    await conn.execute(
        "UPDATE notes SET trashed_at = now() - make_interval(days => %s)"
        " WHERE trash_batch = %s",
        [service.TRASH_DAYS + 1, batch],
    )


# --- what is queued ---------------------------------------------------------------


async def test_a_stored_attachment_is_not_queued(
    db: Conn, store: Storage, alice: User
) -> None:
    added = await add(db, store, alice, await note(db, alice))

    assert added.id not in await queued(db)
    assert await store.exists(Bucket.NOTES, added.id)


async def test_a_failed_upload_stays_queued(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queued before the object is stored: even a crash leaves nothing behind
    that the job does not know of."""
    key = uuid.uuid7()
    monkeypatch.setattr(uuid, "uuid7", lambda: key)
    monkeypatch.setattr(service, "MAX_ATTACHMENT_SIZE", 100)

    with pytest.raises(AttachmentTooLargeError):
        await add(db, store, alice, await note(db, alice))

    assert key in await queued(db)
    assert await tombstone(db, key) is None


async def test_a_deleted_attachment_is_queued(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)

    await service.delete_attachment(db, store, alice.id, plan.id, added.id)

    assert added.id in await queued(db)


async def test_emptying_the_trash_queues_its_attachments(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)
    blijft = await add(db, store, alice, await note(db, alice, "Blijft"))
    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)

    await service.empty_trash(db, alice.id)

    assert await tombstone(db, added.id) == ("", True)
    assert await tombstone(db, blijft.id) == ("a.png", False)
    assert await queued(db) == {added.id}


async def test_old_trash_queues_its_attachments(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)
    batch = await service.delete_note(
        db, alice.id, plan.id, base_revision=plan.revision
    )
    await old_trash(db, batch)

    await service.purge_old_trash(db)

    assert await tombstone(db, added.id) == ("", True)
    assert added.id in await queued(db)


async def test_a_row_gone_for_good_is_queued(
    db: Conn, store: Storage, alice: User
) -> None:
    """Not done by the app, but by a cascade: when a user is removed."""
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)

    await db.execute("DELETE FROM notes WHERE id = %s", [plan.id])

    assert added.id in await queued(db)


async def test_a_tombstone_is_queued_once(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)
    await service.delete_attachment(db, store, alice.id, plan.id, added.id)

    await db.execute("DELETE FROM notes WHERE id = %s", [plan.id])

    cursor = await db.execute(
        "SELECT count(*) FROM note_object_removals WHERE id = %s", [added.id]
    )
    assert await cursor.fetchone() == (1,)


# --- the daily job ----------------------------------------------------------------


@pytest.mark.usefixtures("at_once")
async def test_the_job_removes_queued_objects(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    weg = await add(db, store, alice, plan, "weg.png")
    blijft = await add(db, store, alice, plan, "blijft.png")
    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)
    await service.empty_trash(db, alice.id)
    leeft = await add(db, store, alice, await note(db, alice, "Leeft"))

    await service.remove_queued_objects(db, store)

    for gone in (weg, blijft):
        assert not await store.exists(Bucket.NOTES, gone.id)
    assert await store.exists(Bucket.NOTES, leeft.id)
    assert await queued(db) == set()


async def test_the_job_waits_for_uploads_under_way(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key queued just now may be an upload still being stored."""
    key = uuid.uuid7()
    monkeypatch.setattr(uuid, "uuid7", lambda: key)
    monkeypatch.setattr(service, "MAX_ATTACHMENT_SIZE", 100)
    with pytest.raises(AttachmentTooLargeError):
        await add(db, store, alice, await note(db, alice))

    await service.remove_queued_objects(db, store)

    assert await queued(db) == {key}


@pytest.mark.usefixtures("at_once")
async def test_the_job_keeps_what_it_could_not_remove(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan)
    await db.execute("DELETE FROM notes WHERE id = %s", [plan.id])

    await service.remove_queued_objects(db, storage_nowhere())

    assert await queued(db) == {added.id}
    assert await store.exists(Bucket.NOTES, added.id)


@pytest.mark.usefixtures("at_once")
async def test_the_job_takes_so_many_at_a_time(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = await note(db, alice)
    for name in ("a.png", "b.png", "c.png"):
        await add(db, store, alice, plan, name)
    await db.execute("DELETE FROM notes WHERE id = %s", [plan.id])
    monkeypatch.setattr(service, "MAX_REMOVALS", 2)

    await service.remove_queued_objects(db, store)

    assert len(await queued(db)) == 1


@pytest.mark.usefixtures("at_once")
async def test_an_upload_whose_key_was_taken_fails_and_leaves_nothing(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job took the key while the object was being stored (a very slow
    upload): no row may point at an object that is gone."""
    plan = await note(db, alice)
    key = uuid.uuid7()
    monkeypatch.setattr(uuid, "uuid7", lambda: key)

    async def slow() -> AsyncIterator[bytes]:
        yield PNG[:100]
        await service.remove_queued_objects(db, store)
        yield PNG[100:]

    with pytest.raises(StorageError):
        await service.add_attachment(
            db, store, alice.id, plan.id, name="a.png", chunks=slow()
        )

    assert await tombstone(db, key) is None
    assert not await store.exists(Bucket.NOTES, key)
