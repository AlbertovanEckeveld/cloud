"""Following a [[link]] from the editor: the server says where it goes (N3b)."""

import json
import uuid
from collections.abc import Mapping
from urllib.parse import quote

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
from cloud.modules.notes.errors import InvalidNoteError, NoteNotFoundError
from cloud.modules.notes.links import Kind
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


# --- the service ----------------------------------------------------------------


async def test_a_link_resolves_from_the_notes_own_folder(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    await service.create_note(db, alice.id, title="Plan", body="")
    here = await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=work.id
    )
    source = await service.create_note(
        db, alice.id, title="Bron", body="", folder_id=work.id
    )

    found = await service.resolve_link(db, alice.id, source.id, "Plan#Kop")
    missing = await service.resolve_link(db, alice.id, source.id, "Nieuw")

    assert (found.kind, found.note_id) == (Kind.FOUND, here.id)
    assert (missing.kind, missing.folder_id) == (Kind.MISSING, work.id)


async def test_what_is_no_link_is_refused(db: Conn, alice: User) -> None:
    source = await service.create_note(db, alice.id, title="Bron", body="")

    with pytest.raises(InvalidNoteError):
        await service.resolve_link(db, alice.id, source.id, "Werk//Plan")


async def test_only_from_ones_own_note(db: Conn, alice: User, bob: User) -> None:
    source = await service.create_note(db, alice.id, title="Bron", body="")

    with pytest.raises(NoteNotFoundError):
        await service.resolve_link(db, bob.id, source.id, "Plan")


# --- the route ------------------------------------------------------------------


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


async def new_note(client: Client, title: str, folder: str = "") -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": "", "folder_id": folder}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def follow(
    client: Client, source: uuid.UUID, target: str
) -> tuple[int, dict[str, str]]:
    response = await client.get(f"/notes/{source}/link?to={quote(target)}")
    answer: dict[str, str] = json.loads(response.body or b"{}")
    return response.status, answer


async def test_a_found_link_answers_with_its_address(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    source = await new_note(client, "Bron")

    answer = await follow(client, source, "plan|alias")

    assert answer == (200, {"url": f"/notes/{plan}"})


async def test_a_missing_link_answers_with_what_to_make(
    client: Client, username: str
) -> None:
    await client.login(username)
    source = await new_note(client, "Bron")

    status, answer = await follow(client, source, " Nieuw idee #kop")

    assert (status, answer) == (200, {"title": "Nieuw idee", "folder_id": ""})


async def test_a_link_that_goes_nowhere_says_why(client: Client, username: str) -> None:
    await client.login(username)
    source = await new_note(client, "Bron")

    for target in ("Nergens/Plan", "a\\b", "", "x" * 1001):
        status, answer = await follow(client, source, target)
        assert status == 400, target
        assert answer["error"]


async def test_following_needs_a_login(client: Client) -> None:
    response = await client.get(f"/notes/{uuid.uuid7()}/link?to=Plan")

    assert response.status == 303
    assert response.headers["location"] == "/login"


async def test_not_from_someone_elses_note(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    await other.login(other_username)
    source = await new_note(client, "Bron")

    response = await other.get(f"/notes/{source}/link?to=Plan")

    assert response.status == 404


async def test_the_editor_loads_the_link_features(
    client: Client, username: str
) -> None:
    await client.login(username)
    source = await new_note(client, "Bron")

    page = await client.get(f"/notes/{source}")
    editor = await client.get("/static/notes/editor.js")
    script = await client.get("/static/notes/editor-links.js")

    assert b"/static/notes/editor.js" in page.body
    assert script.status == 200
    # One autocompletion for links and tags, in the editor (N4c-2).
    assert b"./vendor/codemirror-autocomplete.js" in editor.body
    assert b'from "./editor-links.js"' in editor.body
