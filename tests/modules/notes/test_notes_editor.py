"""The note page as an editor: one page, saving by itself (ADR-0006, N2a)."""

import json
import re
import uuid
from collections.abc import Mapping

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from starlette.applications import Starlette

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json")]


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


async def new_note(client: Client) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    response = await client.post("/notes/new", {"csrf_token": token})
    assert response.status == 303, response.body
    found = re.fullmatch(r"/notes/([0-9a-f-]{36})", response.headers["location"])
    assert found is not None
    return uuid.UUID(found.group(1))


def revision_on(page: Response) -> str:
    found = re.search(rb'name="revision" value="(\d+)"', page.body)
    assert found is not None
    return found.group(1).decode()


async def save(
    client: Client, note: uuid.UUID, revision: str, title: str, body: str
) -> Response:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "revision": revision, "title": title, "body": body}
    return await client.post_multipart(f"/notes/{note}", fields, JSON)


# --- one page --------------------------------------------------------------------


async def test_a_new_note_opens_at_once(client: Client, username: str) -> None:
    await client.login(username)

    first, second = await new_note(client), await new_note(client)

    assert b'value="Naamloos"' in (await client.get(f"/notes/{first}")).body
    assert b'value="Naamloos 2"' in (await client.get(f"/notes/{second}")).body


async def test_the_note_page_is_the_editor(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client)

    page = await client.get(f"/notes/{note}")

    assert page.status == 200
    assert b'<textarea class="text-editor" id="body"' in page.body  # without JS too
    assert b'<script type="module" src="/static/notes/editor.js"></script>' in page.body
    assert f'href="/notes/{note}?view=read"'.encode() in page.body


async def test_the_old_pages_are_gone(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client)

    assert (await client.get(f"/notes/{note}/edit")).status == 404
    assert (await client.get("/notes/new")).status == 405


async def test_a_new_note_needs_a_login(client: Client) -> None:
    token = await client.csrf()

    response = await client.post("/notes/new", {"csrf_token": token})

    assert response.status == 303
    assert response.headers["location"] == "/login"


async def test_a_new_note_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post("/notes/new", {"folder_id": ""})

    assert response.status == 403


async def test_a_new_note_in_a_missing_folder_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/new", {"csrf_token": token, "folder_id": str(uuid.uuid7())}
    )

    assert response.status == 400


# --- saving by itself -----------------------------------------------------------


async def test_a_save_answers_with_the_new_revision(
    client: Client, username: str
) -> None:
    await client.login(username)
    note = await new_note(client)
    revision = revision_on(await client.get(f"/notes/{note}"))

    response = await save(client, note, revision, "Plan", "# Stap 1")

    assert response.status == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    answer = json.loads(response.body)
    assert answer["revision"] > int(revision)
    page = await client.get(f"/notes/{note}")
    assert b'value="Plan"' in page.body
    assert b"># Stap 1</textarea>" in page.body


async def test_a_save_on_an_old_revision_is_a_conflict(
    client: Client, username: str
) -> None:
    await client.login(username)
    note = await new_note(client)
    old = revision_on(await client.get(f"/notes/{note}"))
    assert (await save(client, note, old, "Plan", "tab 1")).status == 200

    response = await save(client, note, old, "Plan", "tab 2")

    assert response.status == 409
    answer = json.loads(response.body)
    assert answer["copy_title"] == "Plan (conflictkopie)"
    assert "error" in answer
    assert b">tab 1</textarea>" in (await client.get(f"/notes/{note}")).body


async def test_a_refused_save_says_why(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client)
    revision = revision_on(await client.get(f"/notes/{note}"))

    response = await save(client, note, revision, "a/b", "")

    assert response.status == 400
    assert "zonder [ ]" in json.loads(response.body)["error"]


async def test_someone_elses_note_cannot_be_saved(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    note = await new_note(client)
    revision = revision_on(await client.get(f"/notes/{note}"))
    await other.login(other_username)

    response = await save(other, note, revision, "overgenomen", "")

    assert response.status == 404
    assert b'value="Naamloos"' in (await client.get(f"/notes/{note}")).body


async def test_a_copy_answers_with_its_address(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post_multipart(
        "/notes",
        {"csrf_token": token, "title": "Plan (conflictkopie)", "body": "mijn"},
        JSON,
    )

    assert response.status == 201
    address = json.loads(response.body)["url"]
    assert re.fullmatch(r"/notes/[0-9a-f-]{36}", address)
    assert b">mijn</textarea>" in (await client.get(address)).body


# --- the editor's files ------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/static/notes/editor.js",
        "/static/notes/editor-tags.js",
        "/static/notes/vendor/codemirror-view.js",
    ],
)
async def test_the_editor_files_are_served(client: Client, path: str) -> None:
    response = await client.get(path)

    assert response.status == 200
    assert "javascript" in response.headers["content-type"]


async def test_no_file_outside_the_folder(client: Client) -> None:
    response = await client.get("/static/notes/../../../../pyproject.toml")

    assert response.status == 404
