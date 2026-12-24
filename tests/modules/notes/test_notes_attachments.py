"""Attachments of notes (N5a): stored in RustFS, named and typed here."""

import hashlib
import json
import secrets
import uuid
from collections.abc import AsyncIterator, Mapping

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from cloud.core.config import Secret, StorageConfig
from cloud.core.storage import Bucket, Storage
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import User
from cloud.modules.notes import routes, service
from cloud.modules.notes.errors import (
    AttachmentTooLargeError,
    InvalidNoteError,
    LimitReachedError,
    NoteNotFoundError,
)
from cloud.modules.notes.models import Attachment, Note
from identity_support import seed_user
from storage_support import chunks_of, read_all, storage_for_tests
from web_support import ORIGIN, PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]
PNG = b"\x89PNG\r\n\x1a\n" + secrets.token_bytes(500)
JPEG = b"\xff\xd8\xff\xe0" + secrets.token_bytes(500)
GIF = b"GIF89a" + secrets.token_bytes(500)
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + secrets.token_bytes(500)
HTML = b"<html><script>alert(1)</script></html>"


@pytest_asyncio.fixture
async def store(test_storage_config: StorageConfig) -> AsyncIterator[Storage]:
    yield storage_for_tests(test_storage_config)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def note(conn: Conn, owner: User, title: str = "Plan") -> Note:
    return await service.create_note(conn, owner.id, title=title, body="")


async def add(
    conn: Conn, store: Storage, owner: User, target: Note, name: str, data: bytes
) -> Attachment:
    return await service.add_attachment(
        conn, store, owner.id, target.id, name=name, chunks=chunks_of(data, 100)
    )


async def events(conn: Conn, action: str) -> list[tuple[str | None, str | None]]:
    cursor = await conn.execute(
        "SELECT target_id, details::text FROM audit_events WHERE action = %s",
        [action],
    )
    return [(r[0], r[1]) for r in await cursor.fetchall()]


# --- the service ------------------------------------------------------------------


async def test_an_attachment_comes_back_as_it_was(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)

    added = await add(db, store, alice, plan, "schets.png", PNG)

    assert (added.name, added.content_type, added.size) == (
        "schets.png",
        "image/png",
        len(PNG),
    )
    assert added.sha256 == hashlib.sha256(PNG).hexdigest()
    assert await service.attachments(db, alice.id, plan.id) == [added]
    found, stream = await service.open_attachment(
        db, store, alice.id, plan.id, added.id
    )
    assert found == added and await read_all(stream) == PNG


async def test_the_name_says_nothing_about_the_type(
    db: Conn, store: Storage, alice: User
) -> None:
    added = await add(db, store, alice, await note(db, alice), "foto.png", HTML)

    assert added.content_type == "application/octet-stream"


async def test_a_name_twice_gets_a_number(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    await add(db, store, alice, plan, "schets.png", PNG)

    second = await add(db, store, alice, plan, "Schets.png", PNG)

    assert second.name == "Schets (2).png"


async def test_a_name_must_be_something(db: Conn, store: Storage, alice: User) -> None:
    with pytest.raises(InvalidNoteError):
        await add(db, store, alice, await note(db, alice), "../", PNG)


async def test_too_large_is_refused_and_not_kept(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_ATTACHMENT_SIZE", 100)
    plan = await note(db, alice)

    with pytest.raises(AttachmentTooLargeError):
        await add(db, store, alice, plan, "groot.png", PNG)

    assert await service.attachments(db, alice.id, plan.id) == []


async def test_all_together_stays_within_the_limit(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_ATTACHMENT_BYTES", len(PNG) + 10)
    plan = await note(db, alice)
    await add(db, store, alice, plan, "een.png", PNG)

    with pytest.raises(AttachmentTooLargeError):
        await add(db, store, alice, await note(db, alice, "Ander"), "twee.png", PNG)


async def test_at_most_so_many_per_note(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_ATTACHMENTS", 1)
    plan = await note(db, alice)
    await add(db, store, alice, plan, "een.png", PNG)

    with pytest.raises(LimitReachedError):
        await add(db, store, alice, plan, "twee.png", PNG)


async def test_only_to_ones_own_live_note(
    db: Conn, store: Storage, alice: User, bob: User
) -> None:
    theirs = await note(db, bob, "Van Bob")
    gone = await note(db, alice, "Weg")
    await service.delete_note(db, alice.id, gone.id, base_revision=gone.revision)

    for target in (theirs, gone):
        with pytest.raises(NoteNotFoundError):
            await add(db, store, alice, target, "schets.png", PNG)


async def test_someone_elses_attachment_does_not_exist(
    db: Conn, store: Storage, alice: User, bob: User
) -> None:
    theirs = await note(db, bob, "Van Bob")
    added = await add(db, store, bob, theirs, "geheim.png", PNG)

    with pytest.raises(NoteNotFoundError):
        await service.open_attachment(db, store, alice.id, theirs.id, added.id)
    with pytest.raises(NoteNotFoundError):
        await service.delete_attachment(db, store, alice.id, theirs.id, added.id)
    assert await service.attachments(db, alice.id, theirs.id) == []


async def test_an_attachment_belongs_to_its_note(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    other = await note(db, alice, "Ander")
    added = await add(db, store, alice, plan, "schets.png", PNG)

    with pytest.raises(NoteNotFoundError):
        await service.open_attachment(db, store, alice.id, other.id, added.id)


async def test_a_deleted_attachment_leaves_a_tombstone_only(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan, "schets.png", PNG)

    await service.delete_attachment(db, store, alice.id, plan.id, added.id)

    assert await service.attachments(db, alice.id, plan.id) == []
    assert not await store.exists(Bucket.NOTES, added.id)
    cursor = await db.execute(
        "SELECT name, deleted_at IS NOT NULL FROM note_attachments WHERE id = %s",
        [added.id],
    )
    assert await cursor.fetchone() == ("", True)
    with pytest.raises(NoteNotFoundError):
        await service.open_attachment(db, store, alice.id, plan.id, added.id)


async def test_in_the_trash_unseen_but_counted(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = await note(db, alice)
    await add(db, store, alice, plan, "schets.png", PNG)
    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)
    monkeypatch.setattr(service, "MAX_ATTACHMENT_BYTES", len(PNG) + 10)

    assert await service.attachments(db, alice.id, plan.id) == []
    with pytest.raises(AttachmentTooLargeError):
        await add(db, store, alice, await note(db, alice, "Ander"), "b.png", PNG)


async def test_a_note_gone_during_the_upload_leaves_nothing(
    db: Conn, store: Storage, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First the object, then the row (ADR-0005): no row, no object either."""
    plan = await note(db, alice)
    key = uuid.uuid7()
    monkeypatch.setattr(uuid, "uuid7", lambda: key)

    async def deleted_meanwhile() -> AsyncIterator[bytes]:
        yield PNG[:100]
        await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)
        yield PNG[100:]

    with pytest.raises(NoteNotFoundError):
        await service.add_attachment(
            db, store, alice.id, plan.id, name="a.png", chunks=deleted_meanwhile()
        )

    assert not await store.exists(Bucket.NOTES, key)


async def test_attachments_are_audited_by_id(
    db: Conn, store: Storage, alice: User
) -> None:
    plan = await note(db, alice)
    added = await add(db, store, alice, plan, "schets.png", PNG)
    _, stream = await service.open_attachment(db, store, alice.id, plan.id, added.id)
    await stream.close()
    await service.delete_attachment(db, store, alice.id, plan.id, added.id)

    for action in ("added", "read", "deleted"):
        assert await events(db, f"notes.attachment_{action}") == [(str(added.id), "{}")]


# --- the routes -------------------------------------------------------------------


@pytest_asyncio.fixture
async def other_username(migrated_database: Secret) -> str:
    name = f"o{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await seed_user(conn, name)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    return name


@pytest.fixture
def other(app_state: tuple[Starlette, Mapping[str, object]]) -> Client:
    return Client(*app_state)


async def new_note(client: Client, title: str = "Plan") -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": "", "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def upload(
    client: Client,
    note_id: uuid.UUID,
    name: str,
    data: bytes,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, bytes, Mapping[str, str]]:
    token = await csrf_from(await client.get(f"/notes/{note_id}"))
    response = await client.post_file(
        f"/notes/{note_id}/attachments",
        {"csrf_token": token},
        ("file", name, data),
        headers,
    )
    return response.status, response.body, response.headers


async def uploaded(client: Client, note_id: uuid.UUID, name: str, data: bytes) -> str:
    status, body, _ = await upload(client, note_id, name, data, JSON)
    assert status == 200, body
    url: str = json.loads(body)["url"]
    return url


async def test_an_image_is_shown_and_safe(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)

    url = await uploaded(client, plan, "schets.png", PNG)
    response = await client.get(url)

    assert response.status == 200 and response.body == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"] == (
        "inline; filename*=UTF-8''schets.png"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    policies = [v for k, v in response.all_headers if k == "content-security-policy"]
    assert "sandbox; default-src 'none'" in policies


async def test_anything_else_is_only_downloaded(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)

    url = await uploaded(client, plan, "pagina €.html", HTML)
    response = await client.get(url)

    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''pagina%20%E2%82%AC.html"
    )


async def test_the_note_lists_its_attachments(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)

    status, _, headers = await upload(client, plan, "schets.png", PNG)

    assert status == 303 and headers["location"] == f"/notes/{plan}"
    page = (await client.get(f"/notes/{plan}")).body
    assert b'aria-labelledby="attachments-heading"' in page
    assert b"schets.png" in page
    assert f'action="/notes/{plan}/attachments"'.encode() in page


async def test_the_list_has_a_place_even_without_attachments(
    client: Client, username: str
) -> None:
    """The editor fills it after a paste or a drop (N5c-2), without a reload."""
    await client.login(username)
    plan = await new_note(client)

    page = (await client.get(f"/notes/{plan}")).body

    assert b'<div id="attachments">' in page
    assert b"attachments-heading" not in page


async def test_a_deleted_attachment_is_gone(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)
    url = await uploaded(client, plan, "schets.png", PNG)
    token = await csrf_from(await client.get(f"/notes/{plan}"))

    response = await client.post(f"{url}/delete", {"csrf_token": token})

    assert response.status == 303 and response.headers["location"] == f"/notes/{plan}"
    assert (await client.get(url)).status == 404


async def test_someone_elses_attachments_do_not_exist(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await other.login(other_username)
    theirs = await new_note(other, "Van een ander")
    url = await uploaded(other, theirs, "geheim.png", PNG)
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    assert (await client.get(url)).status == 404
    deleted = await client.post(f"{url}/delete", {"csrf_token": token})
    assert deleted.status == 404
    response = await client.post_file(
        f"/notes/{theirs}/attachments", {"csrf_token": token}, ("file", "x.png", PNG)
    )
    assert response.status == 404
    assert (await other.get(url)).status == 200


async def test_an_upload_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)

    response = await client.post_file(
        f"/notes/{plan}/attachments", {}, ("file", "schets.png", PNG)
    )

    assert response.status == 403


async def test_an_upload_needs_a_login(client: Client) -> None:
    response = await client.post_file(
        f"/notes/{uuid.uuid7()}/attachments",
        {"csrf_token": "x"},
        ("file", "schets.png", PNG),
    )

    assert response.status in (302, 303, 403)


async def test_an_upload_needs_a_file(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client)
    token = await csrf_from(await client.get(f"/notes/{plan}"))

    response = await client.post_multipart(
        f"/notes/{plan}/attachments", {"csrf_token": token, "file": "geen bestand"}
    )

    assert response.status == 400


async def test_a_body_beyond_the_limit_is_refused_unread(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client)
    token = await csrf_from(await client.get(f"/notes/{plan}"))
    data = b"x" * (routes.MAX_UPLOAD_BODY + 1)

    response = await client.post_file(
        f"/notes/{plan}/attachments", {"csrf_token": token}, ("file", "groot", data)
    )

    assert response.status == 413


async def test_too_large_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_ATTACHMENT_SIZE", 100)
    await client.login(username)
    plan = await new_note(client)

    status, body, _ = await upload(client, plan, "schets.png", PNG, JSON)

    assert status == 413
    assert json.loads(body)["error"] == routes.ATTACHMENT_TOO_LARGE


async def test_a_full_note_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_ATTACHMENTS", 0)
    await client.login(username)
    plan = await new_note(client)

    status, body, _ = await upload(client, plan, "schets.png", PNG, JSON)

    assert status == 400
    assert json.loads(body)["error"] == routes.TOO_MANY_ATTACHMENTS


async def test_a_file_without_a_usable_name_is_said(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client)

    status, body, _ = await upload(client, plan, "../", PNG, JSON)

    assert status == 400
    assert json.loads(body)["error"] == routes.ATTACHMENT_NAME_INVALID


async def test_without_a_script_an_error_is_an_error_page(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client)

    status, _, _ = await upload(client, plan, "../", PNG)

    assert status == 400
