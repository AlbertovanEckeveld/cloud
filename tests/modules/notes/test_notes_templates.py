"""Templates (N6b): notes in the top folder "Sjablonen", to start a new
note from."""

import json
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import InvalidNoteError, NoteNotFoundError
from cloud.modules.notes.models import Folder, Note
from identity_support import seed_user
from web_support import ORIGIN, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]
ZONE = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 3, 7, 9, 5, tzinfo=ZONE)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def folder(
    conn: Conn, owner: User, name: str, parent: Folder | None = None
) -> Folder:
    return await service.create_folder(
        conn, owner.id, name=name, parent_id=None if parent is None else parent.id
    )


async def note(
    conn: Conn, owner: User, title: str, body: str = "", where: Folder | None = None
) -> Note:
    return await service.create_note(
        conn,
        owner.id,
        title=title,
        body=body,
        folder_id=None if where is None else where.id,
    )


async def from_template(
    conn: Conn, owner: User, template: Note, where: Folder | None = None
) -> Note:
    return await service.create_from_template(
        conn,
        owner.id,
        template.id,
        folder_id=None if where is None else where.id,
        now=NOW,
    )


# --- which notes are templates ----------------------------------------------------


async def test_the_notes_in_the_top_folder_sjablonen(db: Conn, alice: User) -> None:
    sjablonen = await folder(db, alice, "sjablonen")  # whatever the case
    await note(db, alice, "Vergadering", where=sjablonen)
    await note(db, alice, "Dagnotitie", where=sjablonen)
    dieper = await folder(db, alice, "Oud", sjablonen)
    await note(db, alice, "Dieper", where=dieper)
    await note(db, alice, "Los")

    found = await service.templates(db, alice.id)

    assert [t.title for t in found] == ["Dagnotitie", "Vergadering"]


async def test_only_at_the_top(db: Conn, alice: User) -> None:
    werk = await folder(db, alice, "Werk")
    elders = await folder(db, alice, "Sjablonen", werk)
    await note(db, alice, "Niet", where=elders)

    assert await service.templates(db, alice.id) == []


async def test_none_without_the_folder_or_in_the_trash(db: Conn, alice: User) -> None:
    assert await service.templates(db, alice.id) == []
    sjablonen = await folder(db, alice, "Sjablonen")
    await note(db, alice, "Vergadering", where=sjablonen)
    await service.delete_folder(
        db, alice.id, sjablonen.id, base_revision=sjablonen.revision
    )

    assert await service.templates(db, alice.id) == []


async def test_ones_own_templates_only(db: Conn, alice: User, bob: User) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    await note(db, alice, "Vergadering", where=sjablonen)

    assert await service.templates(db, bob.id) == []


# --- a new note from one ----------------------------------------------------------


async def test_a_new_note_from_a_template(db: Conn, alice: User) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    template = await note(
        db, alice, "Vergadering", "# {{titel}}\n{{datum}} {{tijd}} #overleg", sjablonen
    )
    werk = await folder(db, alice, "Werk")

    made = await from_template(db, alice, template, werk)

    assert (made.title, made.folder_id) == ("Naamloos", werk.id)
    assert made.body == "# Naamloos\n2026-03-07 09:05 #overleg"
    cursor = await db.execute("SELECT tag FROM note_tags WHERE note_id = %s", [made.id])
    assert await cursor.fetchall() == [("overleg",)]
    again = await from_template(db, alice, template, werk)
    assert (again.title, again.body) == (
        "Naamloos 2",
        "# Naamloos 2\n2026-03-07 09:05 #overleg",
    )


async def test_the_template_stays_as_it_is(db: Conn, alice: User) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    template = await note(db, alice, "Vergadering", "{{datum}}", sjablonen)

    await from_template(db, alice, template)

    assert (await service.get_note(db, alice.id, template.id)).body == "{{datum}}"


async def test_only_a_template_is_one(db: Conn, alice: User) -> None:
    los = await note(db, alice, "Los", "{{datum}}")

    with pytest.raises(NoteNotFoundError):
        await from_template(db, alice, los)


async def test_someone_elses_template_does_not_exist(
    db: Conn, alice: User, bob: User
) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    template = await note(db, alice, "Vergadering", "geheim", sjablonen)

    with pytest.raises(NoteNotFoundError):
        await from_template(db, bob, template)


async def test_too_long_once_filled_in_is_refused(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    template = await note(db, alice, "Vergadering", "{{titel}}", sjablonen)
    monkeypatch.setattr(service, "MAX_BODY_LENGTH", 5)

    with pytest.raises(InvalidNoteError):
        await from_template(db, alice, template)


# --- the route --------------------------------------------------------------------


async def new_template(client: Client, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    response = await client.post(
        "/notes/folders",
        {"csrf_token": token, "name": "Sjablonen", "parent_id": ""},
        JSON,
    )
    assert response.status == 201, response.body
    folder_id = json.loads(response.body)["id"]
    fields = {
        "csrf_token": token,
        "title": "Vergadering",
        "body": body,
        "folder_id": folder_id,
    }
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def test_the_new_note_button_takes_a_template(
    client: Client, username: str
) -> None:
    await client.login(username)
    template = await new_template(client, "Op {{datum}}")
    token = await csrf_from(await client.get("/notes"))
    before = datetime.now(ZONE).strftime("%Y-%m-%d")

    response = await client.post(
        "/notes/new",
        {"csrf_token": token, "folder_id": "", "template": str(template)},
        JSON,
    )

    after = datetime.now(ZONE).strftime("%Y-%m-%d")
    assert response.status == 201, response.body
    url = json.loads(response.body)["url"]
    page = (await client.get(url)).body.decode()
    found = re.search(r">Op (\d{4}-\d{2}-\d{2})</textarea>", page)
    assert found is not None and found.group(1) in (before, after)


async def test_a_template_that_is_none_is_not_found(
    client: Client, username: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/new",
        {"csrf_token": token, "folder_id": "", "template": str(uuid.uuid4())},
        JSON,
    )

    assert response.status == 404


async def test_a_template_that_is_no_uuid_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/new", {"csrf_token": token, "folder_id": "", "template": "nee"}, JSON
    )

    assert response.status == 400


async def test_the_tree_marks_the_templates(client: Client, username: str) -> None:
    """What the menus offer (tree.js) comes from the tree on the page."""
    await client.login(username)
    template = await new_template(client, "")

    page = (await client.get("/notes")).body.decode()

    assert re.search(
        rf'data-id="{template}"[^>]*data-template="true"', page
    ) or re.search(rf'data-template="true"[^>]*data-id="{template}"', page)
