"""Links between notes: stored on every save, shown both ways (N3a)."""

import json
import re
import uuid
from collections.abc import Mapping

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import User
from cloud.modules.notes import links, service
from cloud.modules.notes.errors import NoteConflictError
from cloud.modules.notes.links import Resolver
from cloud.modules.notes.models import Note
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


async def stored_links(conn: Conn, note_id: uuid.UUID) -> list[str]:
    cursor = await conn.execute(
        "SELECT target FROM note_links WHERE source_id = %s ORDER BY target",
        [note_id],
    )
    return [r[0] for r in await cursor.fetchall()]


async def backlinks(conn: Conn, owner: User, note: Note) -> list[str]:
    resolver = Resolver(await service.tree(conn, owner.id))
    return [n.title for n in await service.backlinks(conn, owner.id, note, resolver)]


# --- stored with the note -----------------------------------------------------


async def test_links_are_stored_on_create_and_on_every_save(
    db: Conn, alice: User
) -> None:
    note = await service.create_note(
        db, alice.id, title="Bron", body="[[Plan]] en [[Werk/Taken|taken]]"
    )
    assert await stored_links(db, note.id) == ["plan", "werk/taken"]

    await service.update_note(
        db,
        alice.id,
        note.id,
        base_revision=note.revision,
        title="Bron",
        body="Nu alleen [[Idee]]",
    )

    assert await stored_links(db, note.id) == ["idee"]


async def test_a_deleted_note_links_to_nothing(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    note = await service.create_note(db, alice.id, title="Bron", body="[[Plan]]")

    await service.delete_note(db, alice.id, note.id, base_revision=note.revision)

    # In the trash (N4e) its links are kept, for when it comes back; unseen.
    assert await stored_links(db, note.id) == ["plan"]
    tree = await service.tree(db, alice.id)
    assert await service.backlinks(db, alice.id, plan, links.Resolver(tree)) == []


async def test_a_refused_save_keeps_the_old_links(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Bron", body="[[Plan]]")

    with pytest.raises(NoteConflictError):
        await service.update_note(
            db, alice.id, note.id, base_revision=0, title="Bron", body="[[Ander]]"
        )

    assert await stored_links(db, note.id) == ["plan"]


# --- backlinks ------------------------------------------------------------------


async def test_backlinks_are_the_notes_that_link_here(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="[[Plan]]")
    await service.create_note(db, alice.id, title="Bram", body="Zie [[plan|dit]].")
    await service.create_note(db, alice.id, title="Anna", body="[[Plan#Kop]]")
    await service.create_note(db, alice.id, title="Niets", body="[[Ander]]")

    # In order of title; a note linking itself is no backlink.
    assert await backlinks(db, alice, plan) == ["Anna", "Bram"]


async def test_a_link_counts_where_it_resolves(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=work.id)
    # From Werk, [[Plan]] is Werk's own Plan; [[Plan]] at the top is ours.
    await service.create_note(
        db, alice.id, title="In werk", body="[[Plan]]", folder_id=work.id
    )
    await service.create_note(db, alice.id, title="Boven", body="[[Plan]]")

    assert await backlinks(db, alice, plan) == ["Boven"]


async def test_a_path_link_is_a_backlink(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    plan = await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=work.id
    )
    await service.create_note(db, alice.id, title="Bron", body="[[werk/plan]]")

    assert await backlinks(db, alice, plan) == ["Bron"]


async def test_backlinks_are_ones_own_and_live(
    db: Conn, alice: User, bob: User
) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    await service.create_note(db, bob.id, title="Van bob", body="[[Plan]]")
    gone = await service.create_note(db, alice.id, title="Weg", body="[[Plan]]")
    await service.delete_note(db, alice.id, gone.id, base_revision=gone.revision)

    assert await backlinks(db, alice, plan) == []


# --- the pages ------------------------------------------------------------------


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


async def new_note(client: Client, title: str, body: str = "") -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def new_titled(client: Client, title: str, folder: str = "") -> Response:
    token = await csrf_from(await client.get("/notes"))
    return await client.post(
        "/notes/new",
        {"csrf_token": token, "folder_id": folder, "title": title},
        JSON,
    )


async def test_the_reading_view_links_to_the_note(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    source = await new_note(client, "Bron", "Zie [[Plan]] en [[Nieuw idee]].")

    page = await client.get(f"/notes/{source}?view=read")

    assert f'<a class="wikilink" href="/notes/{plan}">Plan</a>'.encode() in page.body
    assert b'data-title="Nieuw idee"' in page.body
    assert b'<script type="module" src="/static/notes/links.js"></script>' in page.body


async def test_a_note_shows_where_it_is_linked_from(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    source = await new_note(client, "Bron", "[[Plan]]")

    for view in ("", "?view=read"):
        page = await client.get(f"/notes/{plan}{view}")
        assert b"Gelinkt vanuit (1)" in page.body
        assert f'<a href="/notes/{source}">Bron</a>'.encode() in page.body

    assert b"Gelinkt vanuit" not in (await client.get(f"/notes/{source}")).body


async def test_someone_elses_links_are_not_shown(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    await other.login(other_username)
    plan = await new_note(client, "Plan")
    await new_note(other, "Geheim", "[[Plan]]")

    page = await client.get(f"/notes/{plan}")

    assert b"Gelinkt vanuit" not in page.body
    assert b"Geheim" not in page.body


async def test_a_missing_link_makes_the_note_it_names(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await new_titled(client, "Nieuw idee")

    assert response.status == 201
    url = json.loads(response.body)["url"]
    assert re.fullmatch(r"/notes/[0-9a-f-]{36}", url)
    assert b'value="Nieuw idee"' in (await client.get(url)).body


async def test_a_title_that_is_taken_or_invalid_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    await new_note(client, "Plan")

    for title in ("plan", "a/b", "x" * 201):
        response = await new_titled(client, title)
        assert response.status == 400, title
        assert json.loads(response.body)["error"]


async def test_the_links_script_is_served(client: Client) -> None:
    response = await client.get("/static/notes/links.js")

    assert response.status == 200
