"""Changes in the tree itself: rename, move and delete in place (N2b)."""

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
from web_support import ORIGIN, PASSWORD, Client, csrf_from

pytestmark = pytest.mark.asyncio

# post() sends these instead of its own Origin, so it is given here too.
JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]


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


async def new_folder(client: Client, name: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    response = await client.post(
        "/notes/folders", {"csrf_token": token, "name": name, "parent_id": ""}
    )
    assert response.status == 201, response.body
    return uuid.UUID(json.loads(response.body)["id"])


async def new_note(
    client: Client, title: str, folder: uuid.UUID | None = None
) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {
        "csrf_token": token,
        "title": title,
        "body": "tekst",
        "folder_id": str(folder or ""),
    }
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


def tree_revision(page: Response, item: uuid.UUID) -> str:
    found = re.search(f'data-id="{item}"\\s+data-revision="(\\d+)"'.encode(), page.body)
    assert found is not None
    return found.group(1).decode()


async def tree_post(
    client: Client, path: str, item: uuid.UUID, **fields: str
) -> Response:
    page = await client.get("/notes")
    return await client.post(
        path,
        {
            "csrf_token": await csrf_from(page),
            "revision": tree_revision(page, item),
            **fields,
        },
    )


# --- what the tree shows ------------------------------------------------------------


async def test_tree_items_carry_what_a_change_needs(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    note = await new_note(client, "Plan", work)

    page = await client.get("/notes")

    assert re.search(
        f'data-kind="folder" data-id="{work}"\\s+data-revision="\\d+" '
        'data-name="Werk"'.encode(),
        page.body,
    )
    assert re.search(
        f'data-kind="note" data-id="{note}" data-revision="\\d+" '
        'data-name="Plan"'.encode(),
        page.body,
    )
    assert b'<script type="module" src="/static/notes/tree.js"></script>' in page.body


# --- the quick switcher (N4b) ---------------------------------------------------


@pytest.mark.parametrize("page", ["/notes", "/notes?q=plan", "note", "folder"])
async def test_every_notes_page_loads_the_switcher(
    client: Client, username: str, page: str
) -> None:
    """Ctrl+O works wherever the tree is: it reads its notes from there."""
    await client.login(username)
    work = await new_folder(client, "Werk")
    note = await new_note(client, "Plan", work)
    address = {"note": f"/notes/{note}", "folder": f"/notes/folders/{work}"}

    response = await client.get(address.get(page, page))

    assert response.status == 200
    script = b'<script type="module" src="/static/notes/switcher.js"></script>'
    assert script in response.body


async def test_the_switcher_is_served(client: Client) -> None:
    response = await client.get("/static/notes/switcher.js")

    assert response.status == 200
    assert "javascript" in response.headers["content-type"]


async def test_without_login_the_notes_pages_stay_closed(client: Client) -> None:
    """The switcher has nothing to show: the tree is never sent."""
    response = await client.get("/notes")

    assert response.status in (302, 303)
    assert b"switcher.js" not in response.body


async def test_names_in_data_attributes_are_escaped(
    client: Client, username: str
) -> None:
    await client.login(username)
    await new_note(client, '"><img src=x onerror=alert(1)>')

    page = await client.get("/notes")

    assert b"<img src=x" not in page.body
    assert b'data-name="&#34;&gt;&lt;img' in page.body


async def test_something_new_goes_next_to_what_is_open(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    note = await new_note(client, "Plan", work)

    page = await client.get(f"/notes/{note}")

    assert f'name="folder_id" value="{work}"'.encode() in page.body
    assert f'data-parent="{work}"'.encode() in page.body


async def test_a_folder_page_has_no_forms_to_change_it(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")

    page = await client.get(f"/notes/folders/{work}")

    assert b"/rename" not in page.body
    assert b"/delete" not in page.body
    assert (await client.get("/notes/folders/new")).status in (404, 405)


# --- notes, from the tree ------------------------------------------------------------


async def test_a_note_is_renamed_in_place(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client, "Plan")

    response = await tree_post(client, f"/notes/{note}/rename", note, title="Q1")

    assert response.status == 200
    answer = json.loads(response.body)
    assert answer["title"] == "Q1"
    page = await client.get(f"/notes/{note}")
    assert b'value="Q1"' in page.body
    assert b">tekst</textarea>" in page.body  # the text stays


async def test_a_rename_says_why_not(client: Client, username: str) -> None:
    await client.login(username)
    await new_note(client, "Ander")
    note = await new_note(client, "Plan")

    taken = await tree_post(client, f"/notes/{note}/rename", note, title="ANDER")
    invalid = await tree_post(client, f"/notes/{note}/rename", note, title="a#b")

    assert taken.status == 400
    assert "Er staat al een notitie" in json.loads(taken.body)["error"]
    assert invalid.status == 400
    assert "zonder [ ]" in json.loads(invalid.body)["error"]


async def test_a_note_is_dragged_into_a_folder(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    note = await new_note(client, "Plan")

    response = await tree_post(client, f"/notes/{note}/move", note, folder_id=str(work))

    assert response.status == 200
    folder_page = await client.get(f"/notes/folders/{work}")
    assert f'href="/notes/{note}"'.encode() in folder_page.body


async def test_a_move_to_a_missing_folder_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    note = await new_note(client, "Plan")

    response = await tree_post(
        client, f"/notes/{note}/move", note, folder_id=str(uuid.uuid7())
    )

    assert response.status == 400


async def test_a_change_on_an_old_revision_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    note = await new_note(client, "Plan")
    page = await client.get("/notes")
    old = tree_revision(page, note)
    token = await csrf_from(page)
    await tree_post(client, f"/notes/{note}/rename", note, title="Nieuw")

    renamed = await client.post(
        f"/notes/{note}/rename", {"csrf_token": token, "revision": old, "title": "X"}
    )
    deleted = await client.post(
        f"/notes/{note}/delete", {"csrf_token": token, "revision": old}, JSON
    )

    assert (renamed.status, deleted.status) == (409, 409)
    assert b'value="Nieuw"' in (await client.get(f"/notes/{note}")).body


async def test_a_note_is_deleted_from_the_tree(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client, "Plan")
    page = await client.get("/notes")

    response = await client.post(
        f"/notes/{note}/delete",
        {"csrf_token": await csrf_from(page), "revision": tree_revision(page, note)},
        JSON,
    )

    assert response.status == 200
    assert set(json.loads(response.body)) == {"trash"}  # for "Ongedaan maken"
    assert (await client.get(f"/notes/{note}")).status == 404


async def test_a_new_note_from_the_tree_answers_its_address(
    client: Client, username: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post("/notes/new", {"csrf_token": token}, JSON)

    assert response.status == 201
    address = json.loads(response.body)["url"]
    assert b'value="Naamloos"' in (await client.get(address)).body


async def test_someone_elses_note_cannot_be_changed(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    note = await new_note(client, "Plan")
    revision = tree_revision(await client.get("/notes"), note)
    await other.login(other_username)
    token = await csrf_from(await other.get("/notes"))

    for action, fields in (("rename", {"title": "x"}), ("move", {"folder_id": ""})):
        response = await other.post(
            f"/notes/{note}/{action}",
            {"csrf_token": token, "revision": revision, **fields},
        )
        assert response.status == 404, action
    assert b'value="Plan"' in (await client.get(f"/notes/{note}")).body


@pytest.mark.parametrize("action", ["rename", "move"])
async def test_tree_changes_need_a_login_and_a_token(
    client: Client, username: str, action: str
) -> None:
    note = uuid.uuid7()
    token = await client.csrf()

    without_login = await client.post(
        f"/notes/{note}/{action}", {"csrf_token": token, "revision": "1"}
    )
    await client.login(username)
    without_token = await client.post(f"/notes/{note}/{action}", {"revision": "1"})

    assert without_login.status == 303
    assert without_login.headers["location"] == "/login"
    assert without_token.status == 403
