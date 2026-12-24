"""The trash (N4e): deleting puts in, restore takes out, emptying ends it."""

import json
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
from cloud.modules.notes import links, routes, service
from cloud.modules.notes.errors import (
    FolderNotFoundError,
    LimitReachedError,
    NameTakenError,
    NoteNotFoundError,
)
from cloud.modules.notes.models import Folder, FolderNode, Note
from identity_support import seed_user
from web_support import ORIGIN, PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def note(
    conn: Conn, owner: User, title: str, body: str = "", folder: Folder | None = None
) -> Note:
    folder_id = None if folder is None else folder.id
    return await service.create_note(
        conn, owner.id, title=title, body=body, folder_id=folder_id
    )


async def trash(conn: Conn, owner: User, item: Note | Folder) -> uuid.UUID:
    if isinstance(item, Note):
        return await service.delete_note(
            conn, owner.id, item.id, base_revision=item.revision
        )
    return await service.delete_folder(
        conn, owner.id, item.id, base_revision=item.revision
    )


async def stored(conn: Conn, table: str, item_id: uuid.UUID) -> tuple[object, ...]:
    query = {
        "notes": "SELECT title, body, trashed_at IS NOT NULL, trash_batch, revision"
        " FROM notes WHERE id = %s",
        "note_folders": "SELECT name, '', trashed_at IS NOT NULL, trash_batch,"
        " revision FROM note_folders WHERE id = %s",
    }[table]
    cursor = await conn.execute(query, [item_id])
    row = await cursor.fetchone()
    assert row is not None
    return tuple(row)


async def titles(conn: Conn, owner: User) -> list[str]:
    tree = await service.tree(conn, owner.id)
    return sorted(
        [n.title for n in tree.notes]
        + [n.title for node in _walk(tree.folders) for n in node.notes]
    )


def _walk(nodes: tuple[FolderNode, ...]) -> list[FolderNode]:
    found = []
    for node in nodes:
        found += [node, *_walk(node.folders)]
    return found


async def folder_names(conn: Conn, owner: User) -> list[str]:
    tree = await service.tree(conn, owner.id)
    return sorted(node.folder.name for node in _walk(tree.folders))


# --- into the trash -----------------------------------------------------------------


async def test_a_deleted_note_keeps_its_content_in_the_trash(
    db: Conn, alice: User
) -> None:
    plan = await note(db, alice, "Plan", "inhoud")

    batch = await trash(db, alice, plan)

    title, body, trashed, in_batch, revision = await stored(db, "notes", plan.id)
    assert (title, body, trashed, in_batch) == ("Plan", "inhoud", True, batch)
    assert isinstance(revision, int) and revision > plan.revision  # synced
    with pytest.raises(NoteNotFoundError):
        await service.get_note(db, alice.id, plan.id)


async def test_a_note_in_the_trash_is_nowhere_else(db: Conn, alice: User) -> None:
    gone = await note(db, alice, "Weg", "#werk zoekwoord")
    here = await note(db, alice, "Hier", "[[Weg]]")
    linking = await note(db, alice, "Linkt", "[[Hier]]")
    await service.set_favourite(db, alice.id, gone.id, on=True)
    await trash(db, alice, linking)

    await trash(db, alice, gone)

    tree = await service.tree(db, alice.id)
    assert [n.title for n in tree.notes] == ["Hier"]
    assert tree.favourites == () and tree.tags == ()
    assert [n.title for n in await service.list_notes(db, alice.id)] == ["Hier"]
    assert await service.search_notes(db, alice.id, "zoekwoord") == []
    assert await service.tagged_notes(db, alice.id, "werk") == []
    hier = await service.get_note(db, alice.id, here.id)
    assert await service.backlinks(db, alice.id, hier, links.Resolver(tree)) == []


async def test_a_note_in_the_trash_cannot_be_changed(db: Conn, alice: User) -> None:
    plan = await note(db, alice, "Plan")
    await trash(db, alice, plan)

    with pytest.raises(NoteNotFoundError):
        await service.update_note(
            db, alice.id, plan.id, base_revision=plan.revision, title="x", body=""
        )
    with pytest.raises(NoteNotFoundError):
        await service.set_favourite(db, alice.id, plan.id, on=True)


async def test_a_folder_goes_in_with_everything_in_it(db: Conn, alice: User) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    kind = await service.create_folder(db, alice.id, name="Kind", parent_id=werk.id)
    plan = await note(db, alice, "Plan", folder=werk)
    diep = await note(db, alice, "Diep", folder=kind)
    earlier = await note(db, alice, "Eerder", folder=werk)
    earlier_batch = await trash(db, alice, earlier)
    buiten = await note(db, alice, "Buiten")

    batch = await trash(db, alice, werk)

    for table, item_id in [
        ("note_folders", werk.id),
        ("note_folders", kind.id),
        ("notes", plan.id),
        ("notes", diep.id),
    ]:
        assert (await stored(db, table, item_id))[2:4] == (True, batch)
    # Deleted before: it stays a batch of its own.
    assert (await stored(db, "notes", earlier.id))[3] == earlier_batch
    assert await titles(db, alice) == [buiten.title]
    assert await folder_names(db, alice) == []


async def test_nothing_goes_into_a_folder_in_the_trash(db: Conn, alice: User) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    plan = await note(db, alice, "Plan")
    await trash(db, alice, werk)

    with pytest.raises(FolderNotFoundError):
        await note(db, alice, "Nieuw", folder=werk)
    with pytest.raises(FolderNotFoundError):
        await service.move_note(
            db, alice.id, plan.id, base_revision=plan.revision, folder_id=werk.id
        )
    with pytest.raises(FolderNotFoundError):
        await service.create_folder(db, alice.id, name="Kind", parent_id=werk.id)


async def test_a_title_in_the_trash_is_free(db: Conn, alice: User) -> None:
    await trash(db, alice, await note(db, alice, "Plan"))
    await trash(db, alice, await service.create_folder(db, alice.id, name="Werk"))

    await note(db, alice, "Plan")
    await service.create_folder(db, alice.id, name="Werk")


async def test_the_trash_counts_toward_the_limits(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the trash could grow without end; and restore is never refused."""
    monkeypatch.setattr(service, "MAX_NOTES", 1)
    monkeypatch.setattr(service, "MAX_FOLDERS", 1)
    await trash(db, alice, await note(db, alice, "Plan"))
    await trash(db, alice, await service.create_folder(db, alice.id, name="Werk"))

    with pytest.raises(LimitReachedError):
        await note(db, alice, "Nog een")
    with pytest.raises(LimitReachedError):
        await service.create_folder(db, alice.id, name="Nog een")


# --- out of it again --------------------------------------------------------------


async def test_a_note_comes_back_as_it_was(db: Conn, alice: User) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    plan = await note(db, alice, "Plan", "#idee inhoud", folder=werk)
    await service.set_favourite(db, alice.id, plan.id, on=True)
    batch = await trash(db, alice, plan)

    back = await service.restore(db, alice.id, batch)

    assert isinstance(back, Note) and back.id == plan.id
    again = await service.get_note(db, alice.id, plan.id)
    assert (again.title, again.body, again.folder_id) == (
        "Plan",
        "#idee inhoud",
        werk.id,
    )
    tree = await service.tree(db, alice.id)
    assert [n.title for n in tree.favourites] == ["Plan"]
    assert [t.tag for t in tree.tags] == ["idee"]
    _, _, trashed, in_batch, _ = await stored(db, "notes", plan.id)
    assert (trashed, in_batch) == (False, None)


async def test_a_folder_comes_back_with_everything_in_it(db: Conn, alice: User) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    kind = await service.create_folder(db, alice.id, name="Kind", parent_id=werk.id)
    await note(db, alice, "Plan", folder=werk)
    await note(db, alice, "Diep", folder=kind)
    earlier = await note(db, alice, "Eerder", folder=werk)
    await trash(db, alice, earlier)
    batch = await trash(db, alice, werk)

    back = await service.restore(db, alice.id, batch)

    assert isinstance(back, Folder) and back.id == werk.id
    assert await folder_names(db, alice) == ["Kind", "Werk"]
    assert await titles(db, alice) == ["Diep", "Plan"]  # not the one before


async def test_a_title_taken_meanwhile_gets_a_suffix(db: Conn, alice: User) -> None:
    first = await trash(db, alice, await note(db, alice, "Plan"))
    second = await trash(db, alice, await note(db, alice, "Plan"))
    await note(db, alice, "Plan")

    one = await service.restore(db, alice.id, first)
    two = await service.restore(db, alice.id, second)

    assert isinstance(one, Note) and one.title == "Plan (teruggezet)"
    assert isinstance(two, Note) and two.title == "Plan (teruggezet 2)"


async def test_a_long_title_stays_within_the_limit(db: Conn, alice: User) -> None:
    long = "x" * service.MAX_TITLE_LENGTH
    batch = await trash(db, alice, await note(db, alice, long))
    await note(db, alice, long)

    back = await service.restore(db, alice.id, batch)

    assert isinstance(back, Note)
    assert back.title.endswith(" (teruggezet)")
    assert len(back.title) == service.MAX_TITLE_LENGTH


async def test_a_folder_name_taken_meanwhile_gets_a_suffix(
    db: Conn, alice: User
) -> None:
    batch = await trash(
        db, alice, await service.create_folder(db, alice.id, name="Werk")
    )
    await service.create_folder(db, alice.id, name="werk")

    back = await service.restore(db, alice.id, batch)

    assert isinstance(back, Folder) and back.name == "Werk (teruggezet)"


async def test_without_its_folder_it_comes_back_at_the_top(
    db: Conn, alice: User
) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    plan = await note(db, alice, "Plan", folder=werk)
    kind = await service.create_folder(db, alice.id, name="Kind", parent_id=werk.id)
    note_batch = await trash(db, alice, plan)
    folder_batch = await trash(db, alice, kind)
    await trash(db, alice, await service.get_folder(db, alice.id, werk.id))

    back = await service.restore(db, alice.id, note_batch)
    folder = await service.restore(db, alice.id, folder_batch)

    assert isinstance(back, Note) and back.folder_id is None
    assert isinstance(folder, Folder) and folder.parent_id is None


async def test_too_deep_by_now_it_comes_back_at_the_top(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_FOLDER_DEPTH", 2)
    boven = await service.create_folder(db, alice.id, name="Boven")
    onder = await service.create_folder(db, alice.id, name="Onder")
    kind = await service.create_folder(db, alice.id, name="Kind", parent_id=onder.id)
    batch = await trash(db, alice, kind)
    # Onder (now without Kind) goes into Boven: Kind would be a third level.
    onder = await service.get_folder(db, alice.id, onder.id)
    await service.move_folder(
        db, alice.id, onder.id, base_revision=onder.revision, parent_id=boven.id
    )

    back = await service.restore(db, alice.id, batch)

    assert isinstance(back, Folder) and back.parent_id is None


async def test_a_folder_name_taken_too_often_is_refused(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_RESTORE_TRIES", 1)  # no suffix to try
    batch = await trash(
        db, alice, await service.create_folder(db, alice.id, name="Werk")
    )
    await service.create_folder(db, alice.id, name="Werk")

    with pytest.raises(NameTakenError):
        await service.restore(db, alice.id, batch)


async def test_restore_is_audited_without_names(db: Conn, alice: User) -> None:
    plan = await note(db, alice, "Plan")
    batch = await trash(db, alice, plan)

    await service.restore(db, alice.id, batch)

    cursor = await db.execute(
        "SELECT target_type, target_id, details::text FROM audit_events"
        " WHERE action = 'notes.restored'"
    )
    assert await cursor.fetchall() == [("note", str(plan.id), "{}")]


async def test_only_ones_own_batch_once(db: Conn, alice: User, bob: User) -> None:
    batch = await trash(db, alice, await note(db, alice, "Plan"))

    with pytest.raises(NoteNotFoundError):
        await service.restore(db, bob.id, batch)
    with pytest.raises(NoteNotFoundError):
        await service.restore(db, alice.id, uuid.uuid7())
    await service.restore(db, alice.id, batch)
    with pytest.raises(NoteNotFoundError):
        await service.restore(db, alice.id, batch)


# --- the trash itself (N4e-2) -------------------------------------------------------


async def test_the_trash_shows_each_batch_by_what_was_on_top(
    db: Conn, alice: User
) -> None:
    await trash(db, alice, await note(db, alice, "Plan"))
    werk = await service.create_folder(db, alice.id, name="Werk")
    kind = await service.create_folder(db, alice.id, name="Kind", parent_id=werk.id)
    await note(db, alice, "Een", folder=werk)
    await note(db, alice, "Twee", folder=kind)
    batch = await trash(db, alice, werk)

    shown = await service.trash(db, alice.id)

    assert [(b.name, b.is_folder, b.notes, b.folders) for b in shown] == [
        ("Werk", True, 2, 1),  # newest first
        ("Plan", False, 0, 0),
    ]
    assert shown[0].id == batch and shown[0].item_id == werk.id
    assert shown[0].expires_at - shown[0].trashed_at == timedelta(
        days=service.TRASH_DAYS
    )


async def test_the_trash_is_ones_own(db: Conn, alice: User, bob: User) -> None:
    await trash(db, alice, await note(db, alice, "Plan"))

    assert await service.trash(db, bob.id) == []


async def test_emptied_leaves_only_tombstones(db: Conn, alice: User) -> None:
    """Gone for good; the rows stay, so an offline client hears of it."""
    plan = await note(db, alice, "Plan", "geheim #werk [[Idee]]")
    await service.set_favourite(db, alice.id, plan.id, on=True)
    werk = await service.create_folder(db, alice.id, name="Werk")
    batch = await trash(db, alice, plan)
    await trash(db, alice, werk)
    blijft = await note(db, alice, "Blijft", "#werk")

    await service.empty_trash(db, alice.id)

    title, body, trashed, in_batch, revision = await stored(db, "notes", plan.id)
    assert (title, body, trashed, in_batch) == ("", "", False, None)
    assert isinstance(revision, int)
    assert (await stored(db, "note_folders", werk.id))[0] == ""
    cursor = await db.execute(
        "SELECT (SELECT count(*) FROM note_links WHERE source_id = %s),"
        " (SELECT count(*) FROM note_tags WHERE note_id = %s),"
        " (SELECT bool_and(deleted_at IS NOT NULL) FROM note_favourites"
        " WHERE note_id = %s),"
        " (SELECT deleted_at IS NOT NULL FROM notes WHERE id = %s)",
        [plan.id, plan.id, plan.id, plan.id],
    )
    assert await cursor.fetchone() == (0, 0, True, True)
    assert await service.trash(db, alice.id) == []
    with pytest.raises(NoteNotFoundError):
        await service.restore(db, alice.id, batch)
    assert (await service.get_note(db, alice.id, blijft.id)).body == "#werk"


async def test_emptying_is_ones_own_and_audited(
    db: Conn, alice: User, bob: User
) -> None:
    await trash(db, alice, await note(db, alice, "Plan"))

    await service.empty_trash(db, bob.id)

    assert len(await service.trash(db, alice.id)) == 1
    cursor = await db.execute(
        "SELECT actor_id, target_id FROM audit_events"
        " WHERE action = 'notes.trash_emptied'"
    )
    assert await cursor.fetchall() == [(bob.id, str(bob.id))]


async def test_after_so_many_days_the_trash_goes_by_itself(
    db: Conn, alice: User, bob: User
) -> None:
    old = await trash(db, alice, await note(db, alice, "Oud"))
    old_folder = await trash(
        db, alice, await service.create_folder(db, alice.id, name="Oude map")
    )
    await trash(db, alice, await note(db, alice, "Nieuw"))
    await trash(db, bob, await note(db, bob, "Van Bob"))
    days = service.TRASH_DAYS
    await db.execute(
        "UPDATE notes SET trashed_at = now() - make_interval(days => %s)"
        " WHERE trash_batch = %s",
        [days + 1, old],
    )
    await db.execute(
        "UPDATE note_folders SET trashed_at = now() - make_interval(days => %s)"
        " WHERE trash_batch = %s",
        [days + 1, old_folder],
    )

    await service.purge_old_trash(db)

    assert [b.name for b in await service.trash(db, alice.id)] == ["Nieuw"]
    assert [b.name for b in await service.trash(db, bob.id)] == ["Van Bob"]
    cursor = await db.execute(
        "SELECT actor_id, target_id FROM audit_events"
        " WHERE action = 'notes.trash_purged'"
    )
    assert await cursor.fetchall() == [(None, str(alice.id))]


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


async def new_note(client: Client, title: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": "", "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def new_folder(client: Client, name: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "name": name, "parent_id": ""}
    response = await client.post("/notes/folders", fields, JSON)
    assert response.status == 201, response.body
    return uuid.UUID(json.loads(response.body)["id"])


async def delete(client: Client, path: str, item: uuid.UUID) -> str:
    token = await csrf_from(await client.get("/notes"))
    revision = await revision_of(client, item)
    response = await client.post(
        f"{path}/delete", {"csrf_token": token, "revision": revision}, JSON
    )
    assert response.status == 200, response.body
    answer: str = json.loads(response.body)["trash"]
    return answer


async def restore(
    client: Client, batch: str, headers: list[tuple[bytes, bytes]]
) -> tuple[int, bytes, Mapping[str, str]]:
    token = await csrf_from(await client.get("/notes"))
    response = await client.post(
        f"/notes/trash/{batch}/restore", {"csrf_token": token}, headers
    )
    return response.status, response.body, response.headers


async def revision_of(client: Client, item: uuid.UUID) -> str:
    page = (await client.get("/notes")).body.decode()
    start = page.index(f'data-id="{item}"')
    marker = 'data-revision="'
    at = page.index(marker, start) + len(marker)
    return page[at : page.index('"', at)]


async def test_a_deleted_note_says_its_batch_and_comes_back(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    batch = await delete(client, f"/notes/{plan}", plan)
    assert b"Plan" not in (await client.get("/notes")).body

    status, body, _ = await restore(client, batch, JSON)
    assert status == 200
    assert json.loads(body) == {"url": f"/notes/{plan}"}
    assert (await client.get(f"/notes/{plan}")).status == 200


async def test_a_folder_with_content_can_be_deleted(
    client: Client, username: str
) -> None:
    await client.login(username)
    werk = await new_folder(client, "Werk")
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": "Plan", "body": "", "folder_id": str(werk)}
    await client.post_multipart("/notes", fields)

    batch = await delete(client, f"/notes/folders/{werk}", werk)

    assert (await client.get(f"/notes/folders/{werk}")).status == 404
    status, body, _ = await restore(client, batch, JSON)
    assert status == 200
    assert json.loads(body) == {"url": f"/notes/folders/{werk}"}


async def test_restore_without_a_script_goes_there(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    batch = await delete(client, f"/notes/{plan}", plan)

    status, _, headers = await restore(client, batch, [(b"origin", ORIGIN)])

    assert status == 303
    assert headers["location"] == f"/notes/{plan}"


async def test_someone_elses_batch_does_not_exist(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await other.login(other_username)
    theirs = await new_note(other, "Van een ander")
    batch = await delete(other, f"/notes/{theirs}", theirs)
    await client.login(username)

    status, _, _ = await restore(client, batch, JSON)

    assert status == 404
    assert b"Van een ander" not in (await other.get("/notes")).body


async def test_restore_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post(f"/notes/trash/{uuid.uuid7()}/restore", {}, JSON)

    assert response.status == 403


async def test_restore_needs_a_login(client: Client) -> None:
    response = await client.post(
        f"/notes/trash/{uuid.uuid7()}/restore", {"csrf_token": "x"}, JSON
    )

    assert response.status in (302, 303, 403)


async def test_restore_names_a_batch_by_uuid(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/trash/plan/restore", {"csrf_token": token}, JSON
    )

    assert response.status == 404  # no such route


async def test_someone_elses_folder_cannot_be_deleted(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await other.login(other_username)
    theirs = await new_folder(other, "Van een ander")
    revision = await revision_of(other, theirs)
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        f"/notes/folders/{theirs}/delete",
        {"csrf_token": token, "revision": revision},
        JSON,
    )

    assert response.status == 404
    assert b"Van een ander" in (await other.get("/notes")).body


async def test_a_name_taken_too_often_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_RESTORE_TRIES", 1)  # no suffix to try
    await client.login(username)
    plan = await new_note(client, "Plan")
    batch = await delete(client, f"/notes/{plan}", plan)
    await new_note(client, "Plan")

    status, body, _ = await restore(client, batch, JSON)

    assert status == 400
    assert json.loads(body)["error"] == routes.NOT_RESTORED


async def test_the_trash_page_lists_and_restores(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    batch = await delete(client, f"/notes/{plan}", plan)

    page = (await client.get("/notes/trash")).body
    assert b'<a class="trash-link" href="/notes/trash" aria-current="page"' in page
    assert b"Plan" in page
    assert f'action="/notes/trash/{batch}/restore"'.encode() in page
    token = await csrf_from(await client.get("/notes"))
    response = await client.post(
        f"/notes/trash/{batch}/restore", {"csrf_token": token, "back": "trash"}
    )

    assert response.status == 303
    assert response.headers["location"] == "/notes/trash"
    assert b"De prullenbak is leeg." in (await client.get("/notes/trash")).body


async def test_restore_goes_back_only_to_the_trash(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    batch = await delete(client, f"/notes/{plan}", plan)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        f"/notes/trash/{batch}/restore",
        {"csrf_token": token, "back": "https://elders.example"},
    )

    assert response.status == 400


async def test_the_trash_is_emptied(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    batch = await delete(client, f"/notes/{plan}", plan)
    token = await csrf_from(await client.get("/notes/trash"))

    response = await client.post("/notes/trash/empty", {"csrf_token": token})

    assert response.status == 303
    assert response.headers["location"] == "/notes/trash"
    status, _, _ = await restore(client, batch, JSON)
    assert status == 404


async def test_emptying_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post("/notes/trash/empty", {})

    assert response.status == 403


async def test_the_trash_needs_a_login(client: Client) -> None:
    page = await client.get("/notes/trash")
    emptied = await client.post("/notes/trash/empty", {"csrf_token": "x"})

    assert page.status == 303 and page.headers["location"] == "/login"
    assert emptied.status in (302, 303, 403)
