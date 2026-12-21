"""The notes pages: only one's own notes, and never a silent overwrite."""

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
from cloud.modules.notes import service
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


async def create(client: Client, title: str, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes/new"))
    response = await client.post_multipart(
        "/notes", {"csrf_token": token, "title": title, "body": body}
    )
    assert response.status == 303, response.body
    found = re.fullmatch(r"/notes/([0-9a-f-]{36})", response.headers["location"])
    assert found is not None
    return uuid.UUID(found.group(1))


def revision_on(page: Response) -> str:
    found = re.search(rb'name="revision" value="(\d+)"', page.body)
    assert found is not None
    return found.group(1).decode()


async def edit(
    client: Client, note_id: uuid.UUID, revision: str, title: str, body: str
) -> Response:
    token = await csrf_from(await client.get(f"/notes/{note_id}/edit"))
    return await client.post_multipart(
        f"/notes/{note_id}",
        {"csrf_token": token, "revision": revision, "title": title, "body": body},
    )


# --- the happy path ------------------------------------------------------------


async def test_a_note_is_created_and_shown(client: Client, username: str) -> None:
    await client.login(username)

    note_id = await create(client, "Boodschappen", "melk\nbrood")

    page = await client.get(f"/notes/{note_id}/edit")
    assert page.status == 200
    assert b'value="Boodschappen"' in page.body
    assert b">melk\nbrood</textarea>" in page.body
    assert page.headers["cache-control"] == "no-store"
    listing = await client.get("/notes")
    assert b"Boodschappen" in listing.body
    assert f'href="/notes/{note_id}"'.encode() in listing.body


async def test_the_form_is_multipart(client: Client, username: str) -> None:
    # Text is then sent as is, not as %C3%A9: a full note fits the 64 KB limit.
    await client.login(username)

    page = await client.get("/notes/new")

    assert b'enctype="multipart/form-data"' in page.body


async def test_an_edit_is_saved(client: Client, username: str) -> None:
    await client.login(username)
    note_id = await create(client, "a", "1")
    revision = revision_on(await client.get(f"/notes/{note_id}/edit"))

    response = await edit(client, note_id, revision, "b", "2")

    assert response.status == 303
    assert response.headers["location"] == f"/notes/{note_id}?saved=1"
    page = await client.get(f"/notes/{note_id}?saved=1")
    assert b"<h1>b</h1>" in page.body
    assert b"Opgeslagen" in page.body


async def test_a_note_is_deleted(client: Client, username: str) -> None:
    await client.login(username)
    note_id = await create(client, "weg", "")
    page = await client.get(f"/notes/{note_id}/edit")

    response = await client.post(
        f"/notes/{note_id}/delete",
        {"csrf_token": await csrf_from(page), "revision": revision_on(page)},
    )

    assert response.status == 303
    assert response.headers["location"] == "/notes"
    assert (await client.get(f"/notes/{note_id}")).status == 404


async def test_the_menu_has_notes(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/notes")

    assert re.search(rb'<a href="/notes" aria-current="page"', page.body)


async def test_an_empty_list_says_so(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/notes")

    assert b"Nog geen notities" in page.body


async def test_the_list_is_paged(client: Client, username: str) -> None:
    await client.login(username)
    for i in range(service.DEFAULT_PAGE_SIZE + 1):
        await create(client, f"n{i}", "")

    first = await client.get("/notes")
    second = await client.get("/notes?page=2")

    assert b'href="/notes?page=2"' in first.body
    assert first.body.count(b'class="note-link"') == service.DEFAULT_PAGE_SIZE
    assert second.body.count(b'class="note-link"') == 1
    assert b'href="/notes?page=1"' in second.body


# --- conflicts -----------------------------------------------------------------


async def test_an_edit_on_an_old_revision_shows_both(
    client: Client, username: str
) -> None:
    await client.login(username)
    note_id = await create(client, "lijst", "begin")
    old = revision_on(await client.get(f"/notes/{note_id}/edit"))
    assert (await edit(client, note_id, old, "lijst", "tab 1")).status == 303

    response = await edit(client, note_id, old, "lijst", "tab 2")

    assert response.status == 409
    assert b"tab 1" in response.body  # the saved version
    assert b"tab 2" in response.body  # the user's version, not lost
    assert b"lijst (conflictkopie)" in response.body
    page = await client.get(f"/notes/{note_id}/edit")
    assert b">tab 1</textarea>" in page.body


async def test_a_delete_on_an_old_revision_is_refused(
    client: Client, username: str
) -> None:
    await client.login(username)
    note_id = await create(client, "a", "1")
    page = await client.get(f"/notes/{note_id}/edit")
    old = revision_on(page)
    assert (await edit(client, note_id, old, "a", "2")).status == 303

    response = await client.post(
        f"/notes/{note_id}/delete",
        {"csrf_token": await csrf_from(page), "revision": old},
    )

    assert response.status == 409
    assert (await client.get(f"/notes/{note_id}")).status == 200


# --- someone else's note -------------------------------------------------------


async def test_someone_elses_note_does_not_exist(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    note_id = await create(client, "privé", "geheim")
    revision = revision_on(await client.get(f"/notes/{note_id}/edit"))
    await other.login(other_username)
    token = await csrf_from(await other.get("/notes"))

    assert (await other.get(f"/notes/{note_id}")).status == 404
    update = await other.post_multipart(
        f"/notes/{note_id}",
        {"csrf_token": token, "revision": revision, "title": "x", "body": "x"},
    )
    delete = await other.post(
        f"/notes/{note_id}/delete", {"csrf_token": token, "revision": revision}
    )

    assert (update.status, delete.status) == (404, 404)
    assert "privé".encode() not in (await other.get("/notes")).body
    assert b">geheim</textarea>" in (await client.get(f"/notes/{note_id}/edit")).body


# --- not logged in, forged, invalid -----------------------------------------------


@pytest.mark.parametrize("path", ["/notes", "/notes/new", f"/notes/{uuid.uuid7()}"])
async def test_without_login_to_the_login_page(client: Client, path: str) -> None:
    response = await client.get(path)

    assert response.status == 303
    assert response.headers["location"] == "/login"


async def test_without_login_nothing_is_stored(client: Client) -> None:
    token = await client.csrf()

    response = await client.post_multipart(
        "/notes", {"csrf_token": token, "title": "x", "body": "x"}
    )

    assert response.status == 303
    assert response.headers["location"] == "/login"


async def test_without_csrf_token_refused(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post_multipart("/notes", {"title": "x", "body": "x"})

    assert response.status == 403
    assert b"Nog geen notities" in (await client.get("/notes")).body


async def test_html_is_shown_as_text(client: Client, username: str) -> None:
    await client.login(username)

    note_id = await create(client, "<img src=x onerror=alert(1)>", "<b>vet</b>")

    page = await client.get(f"/notes/{note_id}")
    assert b"<img src=x" not in page.body
    assert b"&lt;img src=x onerror=alert(1)&gt;" in page.body
    assert b"&lt;b&gt;vet&lt;/b&gt;" in page.body


async def test_too_long_text_is_refused_and_kept(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes/new"))
    text = "x" * (service.MAX_BODY_LENGTH + 1)

    response = await client.post_multipart(
        "/notes", {"csrf_token": token, "title": "lang", "body": text}
    )

    assert response.status == 400
    assert b"langer dan" in response.body
    assert text.encode() in response.body  # the user's work is not lost


async def test_the_longest_note_fits_with_multibyte_characters(
    client: Client, username: str
) -> None:
    # Four bytes each in UTF-8: the worst case must stay under 64 KB.
    await client.login(username)

    note_id = await create(
        client, "🙂" * service.MAX_TITLE_LENGTH, "🙂" * service.MAX_BODY_LENGTH
    )

    assert (await client.get(f"/notes/{note_id}")).status == 200


async def test_a_title_with_a_newline_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes/new"))

    response = await client.post_multipart(
        "/notes", {"csrf_token": token, "title": "twee\nregels", "body": ""}
    )

    assert response.status == 400
    assert b"Een titel is" in response.body


@pytest.mark.parametrize("revision", ["", "abc", "-1", "1" * 30])
async def test_an_invalid_revision_is_refused(
    client: Client, username: str, revision: str
) -> None:
    await client.login(username)
    note_id = await create(client, "a", "")

    response = await edit(client, note_id, revision, "b", "")

    assert response.status == 400


@pytest.mark.parametrize("query", ["page=0", "page=abc", "page=100000"])
async def test_an_invalid_page_is_refused(
    client: Client, username: str, query: str
) -> None:
    await client.login(username)

    assert (await client.get(f"/notes?{query}")).status == 400


async def test_a_path_that_is_no_uuid_is_not_found(
    client: Client, username: str
) -> None:
    await client.login(username)

    assert (await client.get("/notes/../admin/users")).status == 404
    assert (await client.get("/notes/123")).status == 404


async def test_extra_fields_are_refused(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes/new"))
    fields = [("csrf_token", token), ("title", "a"), ("body", "")]
    fields += [(f"f{i}", "x") for i in range(10)]

    response = await client.post_multipart("/notes", fields)

    assert response.status == 400


# --- search ----------------------------------------------------------------------


async def test_search_shows_matches_only(client: Client, username: str) -> None:
    await client.login(username)
    await create(client, "Boodschappen", "melk en brood")
    await create(client, "Vakantie", "tent")

    page = await client.get("/notes?q=brood")

    # The results; the tree beside them still shows every note.
    results = re.findall(rb'class="note-link"[^>]*>([^<]*)<', page.body)
    assert page.status == 200
    assert results == [b"Boodschappen"]
    assert b'value="brood"' in page.body  # the search stays in the field


async def test_the_list_has_a_search_field(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/notes")

    assert b'type="search"' in page.body
    assert b'name="q"' in page.body


async def test_no_matches_says_so(client: Client, username: str) -> None:
    await client.login(username)
    await create(client, "a", "b")

    page = await client.get("/notes?q=fiets")

    assert b"Niets gevonden" in page.body


async def test_a_search_is_shown_as_text(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/notes?q=%22%3E%3Cscript%3Ealert(1)%3C/script%3E")

    assert page.status == 200
    assert b"<script>alert(1)" not in page.body


async def test_paging_keeps_the_search(client: Client, username: str) -> None:
    await client.login(username)
    for i in range(service.DEFAULT_PAGE_SIZE + 1):
        await create(client, f"appel {i}", "")

    page = await client.get("/notes?q=appel")

    assert b'href="/notes?q=appel&amp;page=2"' in page.body


async def test_a_too_long_search_is_refused(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.get(f"/notes?q={'x' * (service.MAX_QUERY_LENGTH + 1)}")

    assert response.status == 400


async def test_an_empty_search_shows_the_list(client: Client, username: str) -> None:
    await client.login(username)
    await create(client, "a", "")

    page = await client.get("/notes?q=")

    assert page.status == 200
    assert b'class="note-link"' in page.body
