"""The notes screen: the tree, the reading view and the folder pages."""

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


def id_in(location: str, prefix: str) -> uuid.UUID:
    found = re.fullmatch(re.escape(prefix) + r"([0-9a-f-]{36})", location)
    assert found is not None, location
    return uuid.UUID(found.group(1))


async def new_folder(
    client: Client, name: str, parent: uuid.UUID | None = None
) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "name": name, "parent_id": str(parent or "")}
    response = await client.post("/notes/folders", fields)
    assert response.status == 201, response.body
    return uuid.UUID(json.loads(response.body)["id"])


async def new_note(
    client: Client, title: str, body: str = "", folder: uuid.UUID | None = None
) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {
        "csrf_token": token,
        "title": title,
        "body": body,
        "folder_id": str(folder or ""),
    }
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return id_in(response.headers["location"], "/notes/")


def revision_on(page: Response) -> str:
    found = re.search(rb'name="revision" value="(\d+)"', page.body)
    assert found is not None
    return found.group(1).decode()


def folder_revision(page: Response, folder: uuid.UUID) -> str:
    """As the tree knows it: tree.js sends it with a change."""
    found = re.search(
        f'data-id="{folder}"\\s+data-revision="(\\d+)"'.encode(), page.body
    )
    assert found is not None
    return found.group(1).decode()


async def folder_action(
    client: Client, folder: uuid.UUID, action: str, **fields: str
) -> Response:
    page = await client.get("/notes")
    return await client.post(
        f"/notes/folders/{folder}/{action}",
        {
            "csrf_token": await csrf_from(page),
            "revision": folder_revision(page, folder),
            **fields,
        },
    )


# --- reading view -----------------------------------------------------------------


async def test_a_note_is_shown_as_markdown(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(client, "Lijst", "## Vandaag\n\n- [ ] melk\n\n[[Weekmenu]]")

    page = await client.get(f"/notes/{note}?view=read")

    assert page.status == 200
    assert b'<h2 id="kop-vandaag">Vandaag</h2>' in page.body
    assert b'type="checkbox"' in page.body
    assert b"<textarea" not in page.body
    assert f'href="/notes/{note}"'.encode() in page.body  # back to editing
    assert page.headers["cache-control"] == "no-store"


async def test_the_reading_view_runs_no_script(client: Client, username: str) -> None:
    await client.login(username)
    note = await new_note(
        client, "XSS", "<script>alert(1)</script>\n[x](javascript:alert(1))"
    )

    page = await client.get(f"/notes/{note}?view=read")

    assert b"<script>alert(1)" not in page.body
    assert b'href="javascript:' not in page.body


# --- the tree ---------------------------------------------------------------------


async def test_the_tree_shows_folders_and_notes(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    plan = await new_note(client, "Plan", folder=work)
    await new_note(client, "Losse notitie")

    page = await client.get(f"/notes/{plan}")

    tree = re.search(rb'<nav class="tree".*?</nav>', page.body, re.DOTALL)
    assert tree is not None
    assert b"Werk" in tree.group(0)
    assert b"Losse notitie" in tree.group(0)
    assert f'href="/notes/{plan}" aria-current="page"'.encode() in tree.group(0)
    # The folder of the current note is open.
    assert b"<details open" in tree.group(0)


async def test_names_in_the_tree_are_text(client: Client, username: str) -> None:
    await client.login(username)
    await new_folder(client, "<img src=x onerror=alert(1)>")

    page = await client.get("/notes")

    assert b"<img src=x" not in page.body


async def test_the_tree_shows_only_ones_own(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    await new_folder(client, "Geheime map")
    await new_note(client, "Geheime notitie")
    await other.login(other_username)

    page = await other.get("/notes")

    assert b"Geheime" not in page.body


# --- notes in folders -------------------------------------------------------------


async def test_a_new_note_goes_in_the_chosen_folder(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    token = await csrf_from(await client.get(f"/notes/folders/{work}"))

    response = await client.post(
        "/notes/new", {"csrf_token": token, "folder_id": str(work)}
    )

    note = id_in(response.headers["location"], "/notes/")
    page = await client.get(f"/notes/{note}")
    assert b'value="Naamloos"' in page.body
    assert f'href="/notes/folders/{work}"'.encode() in page.body  # the path above


async def test_the_edit_form_moves_a_note(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    note = await new_note(client, "Plan")
    form = await client.get(f"/notes/{note}")

    response = await client.post_multipart(
        f"/notes/{note}",
        {
            "csrf_token": await csrf_from(form),
            "revision": revision_on(form),
            "title": "Plan",
            "body": "verplaatst",
            "folder_id": str(work),
        },
    )

    assert response.status == 303
    folder_page = await client.get(f"/notes/folders/{work}")
    assert f'href="/notes/{note}"'.encode() in folder_page.body


async def test_a_move_onto_a_taken_title_changes_nothing(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    await new_note(client, "Plan", folder=work)
    note = await new_note(client, "plan", "oud")
    form = await client.get(f"/notes/{note}")

    response = await client.post_multipart(
        f"/notes/{note}",
        {
            "csrf_token": await csrf_from(form),
            "revision": revision_on(form),
            "title": "plan",
            "body": "nieuw",
            "folder_id": str(work),
        },
    )

    assert response.status == 400
    assert b"Er staat al een notitie met deze titel" in response.body
    assert b">nieuw</textarea>" in response.body  # the user's text is kept
    assert b">oud</textarea>" in (await client.get(f"/notes/{note}")).body


@pytest.mark.parametrize("folder_id", ["abc", str(uuid.uuid7())])
async def test_an_unknown_folder_is_refused(
    client: Client, username: str, folder_id: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post_multipart(
        "/notes",
        {"csrf_token": token, "title": "x", "body": "", "folder_id": folder_id},
    )

    assert response.status == 400


async def test_a_title_with_a_slash_is_explained(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post_multipart(
        "/notes", {"csrf_token": token, "title": "a/b", "body": "", "folder_id": ""}
    )

    assert response.status == 400
    assert b"zonder [ ] # ^ | \\ /" in response.body


# --- folder pages -----------------------------------------------------------------


async def test_a_folder_page_lists_its_contents(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    sub = await new_folder(client, "Projecten", parent=work)
    note = await new_note(client, "Plan", folder=work)

    page = await client.get(f"/notes/folders/{work}")

    assert page.status == 200
    assert f'href="/notes/folders/{sub}"'.encode() in page.body
    assert f'href="/notes/{note}"'.encode() in page.body
    assert f'name="folder_id" value="{work}"'.encode() in page.body


async def test_a_folder_name_is_unique(client: Client, username: str) -> None:
    await client.login(username)
    await new_folder(client, "Werk")
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/folders", {"csrf_token": token, "name": "werk", "parent_id": ""}
    )

    assert response.status == 400
    assert b"Er staat al een map met deze naam" in response.body


async def test_a_folder_is_renamed(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")

    response = await folder_action(client, work, "rename", name="Kantoor")

    assert response.status == 200
    assert json.loads(response.body)["name"] == "Kantoor"
    assert b"Kantoor" in (await client.get(f"/notes/folders/{work}")).body


async def test_a_rename_on_an_old_revision_is_a_conflict(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    page = await client.get("/notes")
    await folder_action(client, work, "rename", name="Kantoor")

    response = await client.post(
        f"/notes/folders/{work}/rename",
        {
            "csrf_token": await csrf_from(page),
            "revision": folder_revision(page, work),
            "name": "X",
        },
    )

    assert response.status == 409
    assert b"Kantoor" in (await client.get(f"/notes/folders/{work}")).body


async def test_a_folder_cannot_go_into_itself(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    sub = await new_folder(client, "Sub", parent=work)

    response = await folder_action(client, work, "move", parent_id=str(sub))

    assert response.status == 400
    assert b"Een map kan niet in zichzelf" in response.body


async def test_a_folder_moves(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    archive = await new_folder(client, "Archief")

    response = await folder_action(client, work, "move", parent_id=str(archive))

    assert response.status == 200
    page = await client.get(f"/notes/folders/{archive}")
    assert f'href="/notes/folders/{work}"'.encode() in page.body


async def test_only_an_empty_folder_is_deleted(client: Client, username: str) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    await new_note(client, "Plan", folder=work)
    empty = await new_folder(client, "Leeg")

    refused = await folder_action(client, work, "delete")
    deleted = await folder_action(client, empty, "delete")

    assert refused.status == 400
    assert b"Deze map is niet leeg" in refused.body
    assert deleted.status == 200
    assert (await client.get(f"/notes/folders/{empty}")).status == 404


async def test_someone_elses_folder_does_not_exist(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")
    revision = folder_revision(await client.get("/notes"), work)
    await other.login(other_username)
    token = await csrf_from(await other.get("/notes"))

    assert (await other.get(f"/notes/folders/{work}")).status == 404
    for action, fields in (
        ("rename", {"name": "x"}),
        ("move", {"parent_id": ""}),
        ("delete", {}),
    ):
        response = await other.post(
            f"/notes/folders/{work}/{action}",
            {"csrf_token": token, "revision": revision, **fields},
        )
        assert response.status == 404, action
    note = await new_note(other, "Van ander")
    form = await other.get(f"/notes/{note}")
    moved = await other.post_multipart(
        f"/notes/{note}",
        {
            "csrf_token": token,
            "revision": revision_on(form),
            "title": "Van ander",
            "body": "",
            "folder_id": str(work),
        },
    )
    assert moved.status == 400
    assert b"Werk" in (await client.get(f"/notes/folders/{work}")).body


async def test_a_folder_page_needs_a_login(client: Client) -> None:
    response = await client.get(f"/notes/folders/{uuid.uuid7()}")

    assert response.status == 303
    assert response.headers["location"] == "/login"


async def test_a_move_into_a_missing_folder_is_explained(
    client: Client, username: str
) -> None:
    await client.login(username)
    work = await new_folder(client, "Werk")

    response = await folder_action(client, work, "move", parent_id=str(uuid.uuid7()))

    assert response.status == 400
    assert b"Die map bestaat niet" in response.body


@pytest.mark.parametrize("name", ["", "a/b", "[[x]]", "x" * 101])
async def test_an_invalid_folder_name_is_explained(
    client: Client, username: str, name: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    response = await client.post(
        "/notes/folders", {"csrf_token": token, "name": name, "parent_id": ""}
    )

    assert response.status == 400
    assert b"Een mapnaam is verplicht" in response.body


async def test_folder_changes_need_a_login(client: Client) -> None:
    token = await client.csrf()
    folder = uuid.uuid7()

    for path in (
        "/notes/folders",
        f"/notes/folders/{folder}/rename",
        f"/notes/folders/{folder}/move",
        f"/notes/folders/{folder}/delete",
    ):
        response = await client.post(path, {"csrf_token": token, "revision": "1"})
        assert response.status == 303, path
        assert response.headers["location"] == "/login"
