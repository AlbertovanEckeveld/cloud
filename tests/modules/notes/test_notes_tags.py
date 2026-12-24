"""#Tags in the text: how they are read, stored and shown (N4c)."""

import uuid
from collections.abc import Mapping
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import User
from cloud.modules.notes import service, tags
from cloud.modules.notes.errors import InvalidNoteError
from cloud.modules.notes.markdown import render, tags_of
from cloud.modules.notes.models import TagCount
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]


# --- reading the tags in a text -------------------------------------------------


def test_the_tags_in_a_text() -> None:
    text = "#Idee voor (#werk), en nog eens #idee.\nOp een nieuwe regel: #Één"

    assert tags_of(text) == ["idee", "werk", "één"]  # once each, in lower case


def test_a_nested_tag_also_counts_as_the_tags_above_it() -> None:
    assert tags_of("#idee/later/ooit") == ["idee", "idee/later", "idee/later/ooit"]


@pytest.mark.parametrize(
    "text",
    [
        "`#inline`",
        "```\n#blok\n```",
        "    #ingesprongen",
        "# Kop",  # a heading, not a tag
        "## Kop met #tag",  # no tags in headings
        "[#tekst](https://example.org)",  # no tag in a link's text
        "een#woord",  # only at the start of a word
        "https://example.org/#anker",
        "#123",  # no letter: an issue number, say
        "# ",
        "&#35;idee",  # an entity, not a #
    ],
)
def test_no_tag(text: str) -> None:
    assert tags_of(text) == []


def test_a_tag_ends_where_its_characters_end() -> None:
    assert tags_of("#plan-b, #a_b. #x/ #2026/plan") == [
        "plan-b",
        "a_b",
        "x",
        "2026/plan",  # "2026" alone has no letter
    ]


def test_at_most_so_many_tags_are_kept() -> None:
    text = " ".join(f"#t{n}" for n in range(tags.MAX_TAGS + 20))

    assert len(tags_of(text)) == tags.MAX_TAGS


def test_a_tag_that_is_too_long_is_text() -> None:
    assert tags_of("#" + "a" * (tags.MAX_TAG_LENGTH + 1)) == []
    assert tags_of("#" + "a" * tags.MAX_TAG_LENGTH) == ["a" * tags.MAX_TAG_LENGTH]


@pytest.mark.parametrize(
    ("written", "tag"),
    [("idee", "idee"), ("Idee/Later", "idee/later"), ("#idee", "idee"), ("Één", "één")],
)
def test_a_tag_asked_for(written: str, tag: str) -> None:
    assert tags.normalize(written) == tag


@pytest.mark.parametrize(
    "written", ["", "123", "a b", "a//b", "/a", "a/", "a<b", "a\nb", "x" * 101]
)
def test_not_a_tag(written: str) -> None:
    assert tags.normalize(written) is None


# --- shown as a link ---------------------------------------------------------------


def test_a_tag_links_to_its_notes() -> None:
    html = render("Zie #Idee/Later.")

    assert '<a class="tag" href="/notes?tag=idee%2Flater">#Idee/Later</a>' in html


def test_a_tag_in_a_heading_stays_text() -> None:
    html = render("## Plan #idee")

    assert '<h2 id="kop-plan-idee">Plan #idee</h2>' in html


# --- stored with the note --------------------------------------------------------


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def stored_tags(conn: Conn, note_id: uuid.UUID) -> list[str]:
    cursor = await conn.execute(
        "SELECT tag FROM note_tags WHERE note_id = %s ORDER BY tag", [note_id]
    )
    return [r[0] for r in await cursor.fetchall()]


@pytest.mark.asyncio
async def test_tags_are_stored_on_create_and_on_every_save(
    db: Conn, alice: User
) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="#werk #idee")
    assert await stored_tags(db, note.id) == ["idee", "werk"]

    await service.update_note(
        db,
        alice.id,
        note.id,
        base_revision=note.revision,
        title="Plan",
        body="Nu alleen #later",
    )

    assert await stored_tags(db, note.id) == ["later"]


@pytest.mark.asyncio
async def test_a_deleted_note_has_no_tags(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="#werk")

    await service.delete_note(db, alice.id, note.id, base_revision=note.revision)

    # In the trash (N4e) its tags are kept, for when it comes back; not counted.
    assert (await service.tree(db, alice.id)).tags == ()


@pytest.mark.asyncio
async def test_the_tree_counts_ones_own_tags(db: Conn, alice: User, bob: User) -> None:
    await service.create_note(db, alice.id, title="Een", body="#werk #idee/later")
    await service.create_note(db, alice.id, title="Twee", body="#werk")
    await service.create_note(db, bob.id, title="Van Bob", body="#werk #geheim")

    tree = await service.tree(db, alice.id)

    assert tree.tags == (
        TagCount("idee", 1),
        TagCount("idee/later", 1),
        TagCount("werk", 2),
    )


@pytest.mark.asyncio
async def test_the_notes_with_a_tag_are_ones_own(
    db: Conn, alice: User, bob: User
) -> None:
    first = await service.create_note(db, alice.id, title="Een", body="#idee/later")
    second = await service.create_note(db, alice.id, title="Twee", body="#Idee")
    await service.create_note(db, alice.id, title="Drie", body="#ander")
    await service.create_note(db, bob.id, title="Van Bob", body="#idee")

    found = await service.tagged_notes(db, alice.id, "Idee")

    assert [n.id for n in found] == [second.id, first.id]  # last changed first
    assert [n.id for n in await service.tagged_notes(db, alice.id, "idee/later")] == [
        first.id
    ]


@pytest.mark.asyncio
async def test_no_notes_for_something_that_is_no_tag(db: Conn, alice: User) -> None:
    with pytest.raises(InvalidNoteError):
        await service.tagged_notes(db, alice.id, "a b")


# --- the pages -----------------------------------------------------------------------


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


async def new_note(client: Client, title: str, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


@pytest.mark.asyncio
async def test_the_tree_shows_the_tags_with_how_many(
    client: Client, username: str
) -> None:
    await client.login(username)
    await new_note(client, "Een", "#werk")
    await new_note(client, "Twee", "#werk #idee")

    page = await client.get("/notes")

    assert b'<nav class="tag-section" aria-label="Tags">' in page.body
    assert b'href="/notes?tag=werk"' in page.body
    assert b'<span class="tag-count">2</span>' in page.body


@pytest.mark.asyncio
async def test_a_tag_page_lists_its_notes(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan", "#werk/nu")
    other = await new_note(client, "Ander", "#prive")

    page = await client.get("/notes?tag=werk")

    assert page.status == 200
    assert b"<h1>#werk</h1>" in page.body
    listed = 'class="note-link" href="/notes/{}"'
    assert listed.format(plan).encode() in page.body
    assert listed.format(other).encode() not in page.body  # in the tree only
    assert b'href="/notes?tag=werk" aria-current="page"' in page.body


@pytest.mark.asyncio
async def test_a_tag_page_without_notes_says_so(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/notes?tag=leeg")

    assert page.status == 200
    assert b"Geen notities met deze tag." in page.body


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["a b", "<script>", "x" * 101, "a\x00b"])
async def test_a_tag_page_refuses_what_is_no_tag(
    client: Client, username: str, tag: str
) -> None:
    await client.login(username)

    page = await client.get(f"/notes?{urlencode({'tag': tag})}")

    assert page.status == 400
    assert b"<script>" not in page.body


@pytest.mark.asyncio
async def test_a_tag_page_shows_nothing_of_someone_else(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await other.login(other_username)
    await new_note(other, "Geheim", "#werk")
    await client.login(username)

    page = await client.get("/notes?tag=werk")

    assert b"Geheim" not in page.body
    assert b'class="tag-section"' in page.body
    assert b"tag-count" not in page.body


@pytest.mark.asyncio
async def test_a_tag_page_needs_a_login(client: Client) -> None:
    page = await client.get("/notes?tag=werk")

    assert page.status in (302, 303)
