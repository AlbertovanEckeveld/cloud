"""Versions of a note (N6a): the text as it was, kept now and then, and put
back on request."""

import re
import uuid
from collections.abc import Mapping
from datetime import timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import NoteConflictError, NoteNotFoundError
from cloud.modules.notes.models import Note
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


@pytest.fixture
def every_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """A version for each save: a test is one transaction, so now() stands
    still and the last version is always "just now"."""
    monkeypatch.setattr(service, "VERSION_EVERY", timedelta(0))


async def note(conn: Conn, owner: User, title: str = "Plan", body: str = "") -> Note:
    return await service.create_note(conn, owner.id, title=title, body=body)


async def save(conn: Conn, owner: User, item: Note, body: str) -> Note:
    changed = await service.update_note(
        conn,
        owner.id,
        item.id,
        base_revision=item.revision,
        title=item.title,
        body=body,
    )
    return changed.item


async def kept(conn: Conn, owner: User, item: Note) -> list[str]:
    """The texts of the versions, newest first."""
    found = await service.versions(conn, owner.id, item.id)
    bodies = []
    for summary in found:
        bodies.append(
            (await service.get_version(conn, owner.id, item.id, summary.id)).body
        )
    return bodies


# --- keeping versions -------------------------------------------------------------


async def test_a_save_keeps_the_text_it_replaces(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="eerste")

    await save(db, alice, plan, "tweede")

    [only] = await service.versions(db, alice.id, plan.id)
    assert only.saved_at == plan.updated_at  # when that text was saved
    assert await kept(db, alice, plan) == ["eerste"]


async def test_while_typing_one_version_is_enough(db: Conn, alice: User) -> None:
    """Saved every second while typing: a version once in VERSION_EVERY."""
    plan = await note(db, alice, body="eerste")
    plan = await save(db, alice, plan, "tweede")

    await save(db, alice, plan, "derde")

    assert await kept(db, alice, plan) == ["eerste"]


@pytest.mark.usefixtures("every_save")
async def test_after_a_while_another(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="eerste")
    plan = await save(db, alice, plan, "tweede")

    await save(db, alice, plan, "derde")

    assert await kept(db, alice, plan) == ["tweede", "eerste"]


@pytest.mark.usefixtures("every_save")
async def test_only_a_changed_text_is_kept(db: Conn, alice: User) -> None:
    empty = await note(db, alice, "Leeg")
    await save(db, alice, empty, "nu iets")
    plan = await note(db, alice, body="tekst")

    await service.update_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Nieuw", body="tekst"
    )

    assert await kept(db, alice, empty) == []  # an empty text is nothing to keep
    assert await kept(db, alice, plan) == []


@pytest.mark.usefixtures("every_save")
async def test_so_many_at_most_the_newest(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_VERSIONS", 3)
    plan = await note(db, alice, body="0")
    for text in ("1", "2", "3", "4", "5"):
        plan = await save(db, alice, plan, text)

    assert await kept(db, alice, plan) == ["4", "3", "2"]


async def test_a_rewritten_link_keeps_the_text_before(db: Conn, alice: User) -> None:
    """Another change rewrote this note's text (N3c): it can be put back."""
    idee = await note(db, alice, "Idee")
    plan = await note(db, alice, "Plan", "zie [[Idee]]")

    await service.rename_note(
        db, alice.id, idee.id, base_revision=idee.revision, title="Gedachte"
    )

    assert (await service.get_note(db, alice.id, plan.id)).body == "zie [[Gedachte]]"
    assert await kept(db, alice, plan) == ["zie [[Idee]]"]


# --- putting one back -------------------------------------------------------------


async def test_a_version_is_put_back(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="oud #werk [[Idee]]")
    plan = await save(db, alice, plan, "nieuw #thuis")
    [version] = await service.versions(db, alice.id, plan.id)

    back = await service.restore_version(
        db, alice.id, plan.id, version.id, base_revision=plan.revision
    )

    assert (back.title, back.body) == ("Plan", "oud #werk [[Idee]]")
    assert back.revision > plan.revision
    cursor = await db.execute(
        "SELECT (SELECT array_agg(tag) FROM note_tags WHERE note_id = %s),"
        " (SELECT array_agg(target) FROM note_links WHERE source_id = %s)",
        [plan.id, plan.id],
    )
    assert await cursor.fetchone() == (["werk"], ["idee"])


async def test_putting_back_keeps_what_it_replaces(db: Conn, alice: User) -> None:
    """Always, also just after another version: so it can be undone."""
    plan = await note(db, alice, body="oud")
    plan = await save(db, alice, plan, "nieuw")
    [version] = await service.versions(db, alice.id, plan.id)

    await service.restore_version(
        db, alice.id, plan.id, version.id, base_revision=plan.revision
    )

    assert await kept(db, alice, plan) == ["nieuw", "oud"]


async def test_putting_back_keeps_the_title(db: Conn, alice: User) -> None:
    """A new title would rewrite links elsewhere: that is a rename, not this."""
    plan = await note(db, alice, body="oud")
    plan = (
        await service.update_note(
            db, alice.id, plan.id, base_revision=plan.revision, title="Ander", body="x"
        )
    ).item
    [version] = await service.versions(db, alice.id, plan.id)

    back = await service.restore_version(
        db, alice.id, plan.id, version.id, base_revision=plan.revision
    )

    assert (back.title, back.body) == ("Ander", "oud")


async def test_a_note_changed_meanwhile_is_not_overwritten(
    db: Conn, alice: User
) -> None:
    plan = await note(db, alice, body="oud")
    seen = await save(db, alice, plan, "nieuw")
    [version] = await service.versions(db, alice.id, plan.id)
    await save(db, alice, seen, "nog nieuwer")

    with pytest.raises(NoteConflictError) as conflict:
        await service.restore_version(
            db, alice.id, plan.id, version.id, base_revision=seen.revision
        )

    assert conflict.value.current.body == "nog nieuwer"


async def test_putting_back_is_audited_by_id(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="oud")
    plan = await save(db, alice, plan, "nieuw")
    [version] = await service.versions(db, alice.id, plan.id)

    await service.restore_version(
        db, alice.id, plan.id, version.id, base_revision=plan.revision
    )

    cursor = await db.execute(
        "SELECT target_type, target_id, details::text FROM audit_events"
        " WHERE action = 'notes.version_restored'"
    )
    assert await cursor.fetchall() == [("note", str(plan.id), "{}")]


# --- whose, and when gone -----------------------------------------------------------


async def test_someone_elses_versions_do_not_exist(
    db: Conn, alice: User, bob: User
) -> None:
    plan = await note(db, alice, body="oud")
    plan = await save(db, alice, plan, "nieuw")
    [version] = await service.versions(db, alice.id, plan.id)

    with pytest.raises(NoteNotFoundError):
        await service.versions(db, bob.id, plan.id)
    with pytest.raises(NoteNotFoundError):
        await service.get_version(db, bob.id, plan.id, version.id)
    with pytest.raises(NoteNotFoundError):
        await service.restore_version(
            db, bob.id, plan.id, version.id, base_revision=plan.revision
        )


async def test_a_version_belongs_to_its_note(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="oud")
    plan = await save(db, alice, plan, "nieuw")
    [version] = await service.versions(db, alice.id, plan.id)
    ander = await note(db, alice, "Ander")

    with pytest.raises(NoteNotFoundError):
        await service.get_version(db, alice.id, ander.id, version.id)
    with pytest.raises(NoteNotFoundError):
        await service.restore_version(
            db, alice.id, ander.id, version.id, base_revision=ander.revision
        )


async def test_in_the_trash_no_versions(db: Conn, alice: User) -> None:
    plan = await note(db, alice, body="oud")
    plan = await save(db, alice, plan, "nieuw")
    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)

    with pytest.raises(NoteNotFoundError):
        await service.versions(db, alice.id, plan.id)


async def test_gone_for_good_its_versions_too(db: Conn, alice: User) -> None:
    """A tombstone keeps nothing of the text: its versions neither."""
    plan = await note(db, alice, body="geheim")
    plan = await save(db, alice, plan, "nieuw")
    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)

    await service.empty_trash(db, alice.id)

    cursor = await db.execute(
        "SELECT count(*) FROM note_versions WHERE note_id = %s", [plan.id]
    )
    assert await cursor.fetchone() == (0,)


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


async def new_note(client: Client, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": "Plan", "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def revision(client: Client, note_id: uuid.UUID) -> str:
    page = (await client.get(f"/notes/{note_id}")).body.decode()
    found = re.search(r'name="revision" value="(\d+)"', page)
    assert found is not None
    return found.group(1)


async def write(client: Client, note_id: uuid.UUID, body: str) -> None:
    token = await csrf_from(await client.get(f"/notes/{note_id}"))
    fields = {
        "csrf_token": token,
        "title": "Plan",
        "body": body,
        "revision": await revision(client, note_id),
    }
    response = await client.post_multipart(f"/notes/{note_id}", fields)
    assert response.status == 303, response.body


def version_ids(page: bytes) -> list[str]:
    return re.findall(
        r'href="/notes/[0-9a-f-]+/versions\?version=([0-9a-f-]+)"', page.decode()
    )


async def test_the_page_shows_versions_and_the_difference(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "oud <script>alert(1)</script>")
    await write(client, plan, "nieuw")

    response = await client.get(f"/notes/{plan}/versions")

    assert response.status == 200
    assert len(version_ids(response.body)) == 1
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in response.body
    assert b"<script>alert(1)" not in response.body
    assert f'action="/notes/{plan}/versions/'.encode() in response.body


async def test_a_note_without_versions_says_so(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "")

    response = await client.get(f"/notes/{plan}/versions")

    assert response.status == 200
    assert b"Nog geen eerdere versies" in response.body


async def test_the_menu_leads_to_the_versions(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "")

    page = (await client.get(f"/notes/{plan}")).body

    assert f'href="/notes/{plan}/versions"'.encode() in page


async def test_a_version_is_put_back_from_the_page(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "oud")
    await write(client, plan, "nieuw")
    page = (await client.get(f"/notes/{plan}/versions")).body
    [version] = version_ids(page)
    token = await csrf_from(await client.get(f"/notes/{plan}/versions"))

    response = await client.post(
        f"/notes/{plan}/versions/{version}/restore",
        {"csrf_token": token, "revision": await revision(client, plan)},
    )

    assert response.status == 303
    assert response.headers["location"] == f"/notes/{plan}"
    editor = (await client.get(f"/notes/{plan}")).body
    assert b">oud</textarea>" in editor


async def test_putting_back_over_a_newer_text_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "oud")
    await write(client, plan, "nieuw")
    [version] = version_ids((await client.get(f"/notes/{plan}/versions")).body)
    seen = await revision(client, plan)
    await write(client, plan, "nog nieuwer")
    token = await csrf_from(await client.get(f"/notes/{plan}/versions"))

    response = await client.post(
        f"/notes/{plan}/versions/{version}/restore",
        {"csrf_token": token, "revision": seen},
    )

    assert response.status == 409
    assert b"intussen gewijzigd" in response.body


async def test_putting_back_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "oud")
    await write(client, plan, "nieuw")
    [version] = version_ids((await client.get(f"/notes/{plan}/versions")).body)

    response = await client.post(
        f"/notes/{plan}/versions/{version}/restore",
        {"csrf_token": "wrong", "revision": await revision(client, plan)},
    )

    assert response.status == 403


async def test_someone_elses_versions_are_not_found(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "oud")
    await write(client, plan, "nieuw")
    [version] = version_ids((await client.get(f"/notes/{plan}/versions")).body)
    await other.login(other_username)
    token = await csrf_from(await other.get("/notes"))

    page = await other.get(f"/notes/{plan}/versions")
    one = await other.get(f"/notes/{plan}/versions?version={version}")
    restore = await other.post(
        f"/notes/{plan}/versions/{version}/restore",
        {"csrf_token": token, "revision": "1"},
    )

    assert (page.status, one.status, restore.status) == (404, 404, 404)


async def test_a_version_that_is_no_uuid_is_not_found(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "")

    response = await client.get(f"/notes/{plan}/versions?version=nee")

    assert response.status == 404


async def test_versions_need_a_login(client: Client) -> None:
    response = await client.get(f"/notes/{uuid.uuid4()}/versions")

    assert response.status == 303
    assert response.headers["location"].startswith("/login")


async def test_putting_back_needs_a_login(client: Client) -> None:
    response = await client.post(
        f"/notes/{uuid.uuid4()}/versions/{uuid.uuid4()}/restore",
        {"csrf_token": "x", "revision": "1"},
    )

    assert response.status in (302, 303, 403)


async def test_a_version_longer_than_allowed_now_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.login(username)
    plan = await new_note(client, "een lange oude tekst")
    await write(client, plan, "kort")
    [version] = version_ids((await client.get(f"/notes/{plan}/versions")).body)
    token = await csrf_from(await client.get(f"/notes/{plan}/versions"))
    monkeypatch.setattr(service, "MAX_BODY_LENGTH", 5)

    response = await client.post(
        f"/notes/{plan}/versions/{version}/restore",
        {"csrf_token": token, "revision": await revision(client, plan)},
    )

    assert response.status == 400
    assert b"langer dan een notitie nu mag zijn" in response.body
