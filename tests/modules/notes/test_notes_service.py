"""Notes: a user's own plain-text notes, never silently overwritten."""

import uuid

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import (
    FolderNotFoundError,
    InvalidNoteError,
    NameTakenError,
    NoteConflictError,
    NoteNotFoundError,
)
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def audit_events(conn: Conn) -> list[tuple[str, str | None, str | None]]:
    # Only this transaction's events (now() is the transaction's start).
    cursor = await conn.execute(
        "SELECT action, target_id, details::text FROM audit_events"
        " WHERE created_at = now() AND action LIKE 'notes.%%' ORDER BY id"
    )
    return [(r[0], r[1], r[2]) for r in await cursor.fetchall()]


# --- create and read ---------------------------------------------------------


async def test_a_note_is_created_and_read_back(db: Conn, alice: User) -> None:
    note = await service.create_note(
        db, alice.id, title="Boodschappen", body="melk\nbrood"
    )

    read = await service.get_note(db, alice.id, note.id)

    assert read == note
    assert (read.title, read.body) == ("Boodschappen", "melk\nbrood")
    assert read.revision > 0  # set by the database, not by us


async def test_line_endings_become_newlines(db: Conn, alice: User) -> None:
    # Browsers send \r\n from a textarea; stored once, the same everywhere.
    note = await service.create_note(db, alice.id, title="regels", body="a\r\nb\rc")

    assert note.body == "a\nb\nc"


async def test_the_title_is_trimmed(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="  Idee  ", body="")

    assert note.title == "Idee"


async def test_the_list_is_newest_first_and_own_only(
    db: Conn, alice: User, bob: User
) -> None:
    first = await service.create_note(db, alice.id, title="eerste", body="")
    second = await service.create_note(db, alice.id, title="tweede", body="")
    await service.create_note(db, bob.id, title="van bob", body="")
    await service.update_note(
        db, alice.id, first.id, base_revision=first.revision, title="eerste", body="nu"
    )

    listed = await service.list_notes(db, alice.id)

    assert [n.id for n in listed] == [first.id, second.id]


async def test_the_list_is_paged(db: Conn, alice: User) -> None:
    for i in range(3):
        await service.create_note(db, alice.id, title=f"n{i}", body="")

    page_one = await service.list_notes(db, alice.id, limit=2)
    page_two = await service.list_notes(db, alice.id, limit=2, offset=2)

    assert len(page_one) == 2
    assert len(page_two) == 1
    assert {n.id for n in page_one}.isdisjoint({n.id for n in page_two})


# --- update and conflicts ----------------------------------------------------


async def test_an_update_gets_a_new_revision(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="a", body="1")

    updated = (
        await service.update_note(
            db, alice.id, note.id, base_revision=note.revision, title="b", body="2"
        )
    ).item

    assert (updated.title, updated.body) == ("b", "2")
    assert updated.revision > note.revision


async def test_an_update_on_an_old_revision_is_a_conflict(
    db: Conn, alice: User
) -> None:
    # Two tabs: both start from the same revision, the second must not win.
    note = await service.create_note(db, alice.id, title="a", body="1")
    first = (
        await service.update_note(
            db, alice.id, note.id, base_revision=note.revision, title="a", body="tab 1"
        )
    ).item

    with pytest.raises(NoteConflictError) as conflict:
        await service.update_note(
            db, alice.id, note.id, base_revision=note.revision, title="a", body="tab 2"
        )

    assert conflict.value.current == first  # shown next to the user's version
    assert (await service.get_note(db, alice.id, note.id)).body == "tab 1"


async def test_a_delete_on_an_old_revision_is_a_conflict(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="a", body="1")
    await service.update_note(
        db, alice.id, note.id, base_revision=note.revision, title="a", body="2"
    )

    with pytest.raises(NoteConflictError):
        await service.delete_note(db, alice.id, note.id, base_revision=note.revision)

    assert (await service.get_note(db, alice.id, note.id)).body == "2"


# --- delete --------------------------------------------------------------------


async def test_a_deleted_note_is_gone_into_the_trash(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="geheim", body="inhoud")

    await service.delete_note(db, alice.id, note.id, base_revision=note.revision)

    with pytest.raises(NoteNotFoundError):
        await service.get_note(db, alice.id, note.id)
    assert await service.list_notes(db, alice.id) == []
    # In the trash (N4e) with its content, until that is emptied; a new
    # revision, so an offline client hears of it.
    cursor = await db.execute(
        "SELECT title, body, trashed_at IS NOT NULL, revision FROM notes WHERE id = %s",
        [note.id],
    )
    row = await cursor.fetchone()
    assert row is not None
    assert row[:3] == ("geheim", "inhoud", True)
    assert row[3] > note.revision


async def test_a_deleted_note_cannot_be_changed(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="a", body="")
    await service.delete_note(db, alice.id, note.id, base_revision=note.revision)

    with pytest.raises(NoteNotFoundError):
        await service.update_note(
            db, alice.id, note.id, base_revision=note.revision, title="b", body=""
        )
    with pytest.raises(NoteNotFoundError):
        await service.delete_note(db, alice.id, note.id, base_revision=note.revision)


# --- someone else's note -------------------------------------------------------


async def test_someone_elses_note_does_not_exist(
    db: Conn, alice: User, bob: User
) -> None:
    # The same error as for a missing note: no way to learn which ids exist.
    note = await service.create_note(db, alice.id, title="van alice", body="privé")

    with pytest.raises(NoteNotFoundError):
        await service.get_note(db, bob.id, note.id)
    with pytest.raises(NoteNotFoundError):
        await service.update_note(
            db, bob.id, note.id, base_revision=note.revision, title="x", body="x"
        )
    with pytest.raises(NoteNotFoundError):
        await service.delete_note(db, bob.id, note.id, base_revision=note.revision)

    assert await service.get_note(db, alice.id, note.id) == note


async def test_a_missing_note_is_not_found(db: Conn, alice: User) -> None:
    with pytest.raises(NoteNotFoundError):
        await service.get_note(db, alice.id, uuid.uuid7())


# --- invalid input -------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("x" * (service.MAX_TITLE_LENGTH + 1), ""),
        ("", ""),  # a title is required: [[links]] find a note by it
        ("   ", ""),
        ("ok", "x" * (service.MAX_BODY_LENGTH + 1)),
        ("twee\nregels", ""),  # a title is one line
        ("nul\x00teken", ""),
        ("ok", "nul\x00teken"),  # PostgreSQL refuses NUL in text anyway
        ("ok", "escape\x1b[31m"),
        ("a[b", ""),  # these would break a [[link|alias]] or a path
        ("a]b", ""),
        ("a#b", ""),
        ("a^b", ""),
        ("a|b", ""),
        ("a/b", ""),
        ("a\\b", ""),
    ],
)
async def test_invalid_input_is_refused(
    db: Conn, alice: User, title: str, body: str
) -> None:
    with pytest.raises(InvalidNoteError):
        await service.create_note(db, alice.id, title=title, body=body)


async def test_the_maximum_lengths_are_allowed(db: Conn, alice: User) -> None:
    note = await service.create_note(
        db,
        alice.id,
        title="x" * service.MAX_TITLE_LENGTH,
        body="é" * service.MAX_BODY_LENGTH,  # counted in characters, not bytes
    )

    assert len(note.body) == service.MAX_BODY_LENGTH


async def test_tabs_are_fine_in_the_body(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="tabs", body="a\tb")

    assert note.body == "a\tb"


async def test_the_database_also_refuses_too_long(db: Conn, alice: User) -> None:
    # Defense in depth: a future code path that skips the service still
    # cannot store more.
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.execute(
            "INSERT INTO notes (id, owner_id, title, body, created_at, updated_at)"
            " VALUES (%s, %s, %s, '', now(), now())",
            [uuid.uuid7(), alice.id, "x" * (service.MAX_TITLE_LENGTH + 1)],
        )


# --- audit ---------------------------------------------------------------------


async def test_changes_are_audited_without_content(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Dagboek", body="geheim")
    updated = (
        await service.update_note(
            db,
            alice.id,
            note.id,
            base_revision=note.revision,
            title="Dagboek",
            body="x",
        )
    ).item
    await service.delete_note(db, alice.id, note.id, base_revision=updated.revision)

    events = await audit_events(db)

    assert [e[0] for e in events] == ["notes.created", "notes.updated", "notes.deleted"]
    assert {e[1] for e in events} == {str(note.id)}
    assert all(
        "Dagboek" not in (e[2] or "") and "geheim" not in (e[2] or "") for e in events
    )


async def test_reading_is_not_audited(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="a", body="")

    await service.get_note(db, alice.id, note.id)
    await service.list_notes(db, alice.id)

    assert [e[0] for e in await audit_events(db)] == ["notes.created"]


@pytest.mark.parametrize(
    ("limit", "offset"), [(0, 0), (service.MAX_PAGE_SIZE + 1, 0), (10, -1)]
)
async def test_an_invalid_page_is_refused(
    db: Conn, alice: User, limit: int, offset: int
) -> None:
    with pytest.raises(InvalidNoteError):
        await service.list_notes(db, alice.id, limit=limit, offset=offset)


# --- search ----------------------------------------------------------------------


async def search_titles(conn: Conn, owner: User, query: str) -> list[str]:
    return [n.title for n in await service.search_notes(conn, owner.id, query)]


async def test_search_finds_words_in_title_and_text(db: Conn, alice: User) -> None:
    await service.create_note(db, alice.id, title="Boodschappen", body="melk en brood")
    await service.create_note(db, alice.id, title="Vakantie", body="tent, slaapzak")

    assert await search_titles(db, alice, "brood") == ["Boodschappen"]
    assert await search_titles(db, alice, "vakantie") == ["Vakantie"]
    assert await search_titles(db, alice, "fiets") == []


async def test_search_knows_regular_dutch_plurals(db: Conn, alice: User) -> None:
    # PostgreSQL's Dutch stemmer: regular forms only ("huizen" is not "huis").
    await service.create_note(db, alice.id, title="Lezen", body="een boek kopen")

    assert await search_titles(db, alice, "boeken") == ["Lezen"]


async def test_a_match_in_the_title_ranks_first(db: Conn, alice: User) -> None:
    await service.create_note(db, alice.id, title="Recepten", body="soep met tomaat")
    await service.create_note(db, alice.id, title="Tomaat", body="kweken op het balkon")

    assert await search_titles(db, alice, "tomaat") == ["Tomaat", "Recepten"]


async def test_search_takes_quotes_and_minus(db: Conn, alice: User) -> None:
    await service.create_note(db, alice.id, title="a", body="melk brood kaas")
    await service.create_note(db, alice.id, title="b", body="melk brood")
    await service.create_note(db, alice.id, title="c", body="brood melk")

    assert await search_titles(db, alice, '"melk brood" -kaas') == ["b"]


async def test_search_only_finds_own_live_notes(
    db: Conn, alice: User, bob: User
) -> None:
    await service.create_note(db, bob.id, title="geheim", body="wachtwoord")
    gone = await service.create_note(db, alice.id, title="oud", body="wachtwoord")
    await service.delete_note(db, alice.id, gone.id, base_revision=gone.revision)

    assert await search_titles(db, alice, "wachtwoord") == []


@pytest.mark.parametrize("query", ["&|!:*()", "'; DROP TABLE notes; --", "de het een"])
async def test_odd_queries_find_nothing_without_errors(
    db: Conn, alice: User, query: str
) -> None:
    await service.create_note(db, alice.id, title="iets", body="tekst")

    assert await search_titles(db, alice, query) == []


@pytest.mark.parametrize(
    "query", ["", "   ", "x" * (service.MAX_QUERY_LENGTH + 1), "a\x00b", "a\nb"]
)
async def test_an_invalid_query_is_refused(db: Conn, alice: User, query: str) -> None:
    with pytest.raises(InvalidNoteError):
        await service.search_notes(db, alice.id, query)


async def test_search_is_paged(db: Conn, alice: User) -> None:
    for i in range(3):
        await service.create_note(db, alice.id, title=f"appel {i}", body="")

    first = await service.search_notes(db, alice.id, "appel", limit=2)
    rest = await service.search_notes(db, alice.id, "appel", limit=2, offset=2)

    assert (len(first), len(rest)) == (2, 1)


# --- a new note without a title ----------------------------------------------------


async def test_a_new_note_gets_the_first_free_name(db: Conn, alice: User) -> None:
    first = await service.create_untitled_note(db, alice.id)
    second = await service.create_untitled_note(db, alice.id)
    await service.delete_note(db, alice.id, first.id, base_revision=first.revision)
    third = await service.create_untitled_note(db, alice.id)

    assert (first.title, second.title, third.title) == (
        "Naamloos",
        "Naamloos 2",
        "Naamloos",
    )
    assert second.body == ""


async def test_a_new_note_counts_per_folder_and_ignores_case(
    db: Conn, alice: User, bob: User
) -> None:
    folder = await service.create_folder(db, alice.id, name="Werk")
    await service.create_note(db, alice.id, title="naamloos", body="")
    await service.create_untitled_note(db, bob.id)

    top = await service.create_untitled_note(db, alice.id)
    inside = await service.create_untitled_note(db, alice.id, folder_id=folder.id)

    assert top.title == "Naamloos 2"
    assert (inside.title, inside.folder_id) == ("Naamloos", folder.id)


async def test_a_new_note_only_goes_in_ones_own_folder(
    db: Conn, alice: User, bob: User
) -> None:
    folder = await service.create_folder(db, bob.id, name="Van Bob")

    with pytest.raises(FolderNotFoundError):
        await service.create_untitled_note(db, alice.id, folder_id=folder.id)


# --- renaming, apart from the text ------------------------------------------------


async def test_a_rename_keeps_the_text(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="stap 1")

    renamed = (
        await service.rename_note(
            db, alice.id, note.id, base_revision=note.revision, title="  Plan Q1 "
        )
    ).item

    assert (renamed.title, renamed.body) == ("Plan Q1", "stap 1")
    assert renamed.revision > note.revision
    assert ("notes.renamed", str(note.id), "{}") in await audit_events(db)


async def test_a_rename_on_an_old_revision_is_a_conflict(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="")
    await service.update_note(
        db, alice.id, note.id, base_revision=note.revision, title="Plan", body="x"
    )

    with pytest.raises(NoteConflictError):
        await service.rename_note(
            db, alice.id, note.id, base_revision=note.revision, title="Ander"
        )


async def test_a_rename_is_checked_like_a_title(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="")
    await service.create_note(db, alice.id, title="Ander", body="")

    with pytest.raises(InvalidNoteError):
        await service.rename_note(
            db, alice.id, note.id, base_revision=note.revision, title="a/b"
        )
    with pytest.raises(NameTakenError):
        await service.rename_note(
            db, alice.id, note.id, base_revision=note.revision, title="ander"
        )


async def test_only_the_owner_renames(db: Conn, alice: User, bob: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="")

    with pytest.raises(NoteNotFoundError):
        await service.rename_note(
            db, bob.id, note.id, base_revision=note.revision, title="Van Bob"
        )


async def test_the_tree_knows_each_notes_revision(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="")

    tree = await service.tree(db, alice.id)

    assert tree.notes[0].revision == note.revision
